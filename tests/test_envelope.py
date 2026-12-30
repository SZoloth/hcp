import json
import os
import random
import re
import tempfile
import unittest
from unittest import mock

from hcp import envelope, gitinfo, schema, tokens, validate
from hcp.adapters import _common
from hcp.adapters._common import user_text
from hcp.scrub import privacy
from hcp.model import LEFT_OUT, SCRUB_CHARS, Collector, Event, Ref, Session, Signals
from tests.test_gitinfo import HAVE_GIT, git, write

UUID = "7d1c9a52-3b0e-4f10-9c2a-0d6e5f4a8b11"
SECRETS = {
    "anthropic": "sk-ant-api03-" + "A" * 40,
    "github": "ghp_" + "b" * 36,
    "aws": "AKIA" + "Q" * 16,
    "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcDEF123_-xyzXYZ",
    "url": "hunter2hunter2",
    "assign": "abc123def456ghi",
}


def U(text):
    return Event("user", text)


def A(text):
    return Event("assistant", text)


def R(question, words):
    return _common.answer(question, words)


def C(cmd, ok=True, detail=""):
    return Event("call", cmd, ok, detail, "bash")


def E(path):
    return Event("call", path, True, tool="edit")


def session(events, signals=None, sid="s-1", **kw):
    ref = Ref(kw.pop("harness", "claude_code"), sid, "/x/t.jsonl", kw.pop("cwd", ""), 0.0)
    return Session(ref, signals or Signals(), list(events), kw.pop("model", "claude-sonnet-5-5"), kw.pop("branch", ""),
                   kw.pop("last_active", "2026-12-21T18:04:11Z"), kw.pop("bytes_scanned", 4200000), kw.pop("truncated", True))


def rich(sid="s-1", n=1):
    events = [
        U("Add a retry wrapper around the sync client and make sure the tests still pass"),
        A("I'll start by reading src/sync/client.py. Then I'll add the wrapper."),
        C("pytest -q tests/test_client.py", False, "FAILED tests/test_client.py::test_retry - AssertionError: expected 3 calls, got 1"),
        E("/Users/alice/proj/src/sync/client.py"),
        E("/Users/alice/proj/tests/test_client.py"),
        C("git status --short", True),
        C("npm run build", False, "error TS2322: Type 'string' is not assignable to type 'number'."),
        U("also bump the version in pyproject and update the changelog entry for 2.4.1"),
        A("Done with the wrapper. Next I'll bump the version, then run the full suite. Remaining: changelog."),
    ] * n
    sig = Signals(context_tokens=182000, context_window=200000, rate_limited=True,
                  rate_limit_note="5-hour limit reached - resets 11pm", resets_at="2026-12-21T23:00:00Z", quota_used_pct=88.0)
    return session(events, sig, sid=sid, branch="main")


def noisy(seed, events=300, width=2500, sid="s-1"):
    rng = random.Random(seed)
    words = ["refactor", "parser", "token", "retry", "src/hcp/envelope.py", "sk-live", "/Users/alice/work", "{}", "--flag", "été", "42"]
    text = lambda: " ".join(rng.choice(words) for _ in range(rng.randint(3, width // 6)))  # noqa: E731
    evs = []
    for i in range(events):
        kind = rng.choice(["user", "assistant", "command", "command", "edit"])
        if kind == "command":
            evs.append(C("cmd-%d %s" % (i, text()), rng.choice([True, False, None]), text()))
        elif kind == "edit":
            evs.append(E("/Users/alice/proj/%s/f%d.py" % (text().replace(" ", "/")[:300], i)))
        else:
            evs.append(Event(kind, text()))
    return session(evs, Signals(context_tokens=170000, context_window=200000), sid=sid)


def setUpModule():
    privacy(False)   # the default, whatever an in-process CLI test left behind


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = os.path.realpath(tmp.name)
        self.plain = os.path.join(self.tmp, "plain")
        os.makedirs(self.plain)
        patch = mock.patch.dict(os.environ, {"HOME": self.tmp, "CLAUDE_CONFIG_DIR": self.tmp, "CODEX_HOME": self.tmp,
                                             "GEMINI_CLI_HOME": self.tmp, "OPENCODE_DATA_DIR": self.tmp,
                                             "GIT_CEILING_DIRECTORIES": self.tmp})
        patch.start()
        self.addCleanup(patch.stop)

    def build(self, sess, cwd=None, **kw):
        kw.setdefault("max_tokens", schema.MAX_TOKENS)
        return envelope.build(sess, self.plain if cwd is None else cwd, **kw)

    def full(self, sess, cwd=None, **kw):
        """The built envelope with every omitted optional field back at its empty value."""
        return envelope.expand(self.build(sess, cwd, **kw))

    def repo(self):
        root = os.path.join(self.tmp, "proj")
        os.makedirs(root)
        git(root, "init", "-q", "-b", "main")
        write(root, "a.txt", "one\n")
        git(root, "add", ".")
        git(root, "commit", "-q", "-m", "chore: init")
        return root


def dropped(cp):
    return cp.get("provenance", {}).get("dropped", 0)


def said(cp):
    return cp.get("messages", [])


# The skeleton (required fields only, optional ones omitted) costs about 96 tokens by hcp.tokens.count_json;
# a session id and the pressure counters raise the floor to the values below.
FLOOR = 160          # budgets from here fit any session with a short id
FLOOR_UUID = 210     # ... and one with a real UUID session id
RETIRED = ("goal", "recent_intents", "last_assistant_state", "next_action", "open_blockers", "recent_commands_or_errors", "files_touched")


class Tail(Base):
    """The envelope carries the end of the conversation word for word."""

    def test_messages_are_verbatim_labelled_and_oldest_first(self):
        cp = self.build(session([U("one, please"), A("Tried it. It failed; next I'll retry."), C("make", False, "boom"), U("ok")]))
        self.assertEqual(said(cp), ["user: one, please", "agent: Tried it. It failed; next I'll retry.", "user: ok"])
        self.assertEqual(validate.errors(cp), [])

    def test_the_fields_that_rules_filled_are_no_longer_emitted(self):
        cp = self.build(rich(sid=UUID))
        self.assertEqual([k for k in RETIRED if k in cp], [])
        self.assertTrue(set(schema.REQUIRED) <= set(cp))
        order = list(schema.SCHEMA["properties"])
        self.assertEqual(list(cp), sorted(cp, key=order.index))   # keys come out in schema order

    def test_a_session_without_message_text_gives_git_state_only(self):
        cp = self.build(session([C("make", False, "boom"), E("/x/a.py")]))
        self.assertEqual([k for k in RETIRED + ("messages",) if k in cp], [])
        self.assertEqual(cp["model"], "claude-sonnet-5-5")

    def test_a_scan_that_met_no_ask_opens_with_the_first_one(self):
        sess = session([A("Migrated 40 of 90 modules.")])
        sess.goal = "Migrate every module to the new logging API."
        self.assertEqual(said(self.build(sess)), ["user: Migrate every module to the new logging API.", "… some messages not read", "agent: Migrated 40 of 90 modules."])
        sess.events.insert(0, U("carry on"))   # the scan met a later ask and not the first: both are carried, and not as neighbours
        self.assertEqual(said(self.build(sess)), ["user: Migrate every module to the new logging API.", "… some messages not read", "user: carry on",
                                                  "agent: Migrated 40 of 90 modules."])
        sess.events.insert(0, U(sess.goal))   # and when it met the first one, that is not said twice
        self.assertEqual(said(self.build(sess)), ["user: Migrate every module to the new logging API.", "user: carry on", "agent: Migrated 40 of 90 modules."])

    def test_older_replies_follow_from_the_newest_back_while_the_envelope_is_under_the_target(self):
        texts = ["reply %d " % i + " ".join("w%d" % n for n in range(20)) for i in range(12)]
        cp = self.build(session([U("go")] + [A(t) for t in texts]))
        self.assertEqual(said(cp)[:2], ["user: go", "…"])
        got = [m[len("agent: "):] for m in said(cp)[2:]]
        self.assertGreater(len(got), 2)
        self.assertEqual([g.split()[1] for g in got], [str(i) for i in range(12 - len(got), 12)])   # a run without a gap, up to the newest
        self.assertEqual(got[1:], texts[len(texts) - len(got) + 1:])
        self.assertLessEqual(tokens.count_json(cp), schema.TARGET_TOKENS)

    def test_a_long_older_reply_is_cut_so_that_older_ones_still_fit(self):
        long = "start %d " + "middle part of it " * 200 + "end %d"
        cp = self.build(session([U("go")] + [A(long % (i, i)) for i in range(6)] + [A("done")]))
        got = said(cp)[2:-1]
        self.assertGreater(len(got), 1)
        for line in got:
            self.assertRegex(line, r"^agent: start (\d) .* … .* end \1$")
        self.assertLessEqual(tokens.count_json(cp), schema.TARGET_TOKENS)

    def test_a_long_last_reply_keeps_its_start_and_its_end_and_leaves_no_room_for_older_ones(self):
        cp = self.build(session([A("short and old"), U("go"), A("first " + "word " * 3000 + "last")]))
        self.assertEqual(said(cp)[:2], ["…", "user: go"])
        self.assertRegex(said(cp)[2], r"^agent: first word .* … .*word last$")
        self.assertEqual(len(said(cp)), 3)
        self.assertTrue(950 < tokens.count(said(cp)[2]) < 1010)

    def test_a_long_message_of_the_users_keeps_its_start_and_its_end(self):
        cp = self.build(session([U("start here " + "filler words here " * 2000 + "and the last thing is to run make check")]))
        (line,) = said(cp)
        self.assertRegex(line, r"^user: start here filler .* … .* and the last thing is to run make check$")
        head, tail = line.split(" … ")
        self.assertLess(abs(len(head) - len(tail)), 40)

    def test_one_endless_word_is_cut_inside(self):
        cp = self.build(session([U("x" * 9000), A("x" * 9000), A("done")]))
        self.assertRegex(said(cp)[0], r"^user: x{100,} … x{100,}$")

    def test_a_lower_stop_keeps_what_comes_first_in_the_order(self):
        long = "alpha beta gamma delta " * 50
        turns = [U("first " + long), A("older " + long), U("other " + long), A("older " + long), U("newest " + long), A("last " + long)]
        want = ["newest", "last", "first", "other"]   # and older replies only under the target
        seen = 0
        for stop in range(220, schema.MAX_TOKENS + 1, 20):
            with self.subTest(stop=stop):
                cp = self.build(session(turns), max_tokens=stop)
                self.assertLessEqual(tokens.count_json(cp), stop)
                got = {m.split()[1] for m in said(cp) if not m.startswith("…")}
                self.assertEqual(got, set(want[:len(got)]))
                self.assertGreaterEqual(len(got), seen)
                seen = len(got)
        self.assertEqual(seen, 4)

    def test_what_passes_the_target_is_the_users_words_the_last_reply_and_the_calls(self):
        turns = [e for i in range(15) for e in (U("Ask %d: keep the diff small and do not touch the lock file." % i), A("older reply " * 30))]
        cp = self.build(session(turns + [A(("the last reply " * 60).strip())]))
        self.assertGreater(tokens.count_json(cp), schema.TARGET_TOKENS)
        self.assertEqual([m for m in said(cp) if m.startswith("agent: ")], ["agent: " + ("the last reply " * 60).strip()])
        self.assertEqual(sum(m.startswith("user: Ask") for m in said(cp)), 15)
        self.assertNotIn("model", cp)

    def test_the_other_messages_stop_at_the_ceiling_and_the_oldest_go_first(self):
        asks = ["Ask %d: keep the diff small and do not touch the lock file, whatever the linter says." % i for i in range(200)]
        cp = self.build(session([e for ask in asks for e in (U(ask), A("fine " * 20))]))
        self.assertTrue(schema.MAX_TOKENS - 60 < tokens.count_json(cp) <= schema.MAX_TOKENS, tokens.count_json(cp))
        mine = [m[len("user: "):] for m in said(cp) if m.startswith("user: ")]
        self.assertEqual(mine, asks[:1] + asks[len(asks) - len(mine) + 1:])
        self.assertIn("… %d user messages left out" % (len(asks) - len(mine)), said(cp))

    def test_no_message_takes_more_than_its_part(self):
        long = "alpha beta gamma delta " * 1500
        cp = self.build(session([U("first " + long), A(long), U("other " + long), U("other " + long), U("newest " + long), A("last " + long)] + [C("make", True)]))
        cost = {m.split()[1]: tokens.count(m.partition(": ")[2]) for m in said(cp) if m != "…"}
        self.assertTrue(780 <= cost["newest"] <= 800, cost)   # the two that come first leave no room for the rest
        self.assertGreater(cost["last"], 900)
        self.assertTrue(1900 < tokens.count_json(cp) <= schema.MAX_TOKENS)
        cp = self.build(session([U("first " + long), A(long), U("other " + long), U("other " + long), U("go"), A("ok")]))
        cost = [tokens.count(m.partition(": ")[2]) for m in said(cp) if m.startswith("user: ")]
        self.assertTrue(780 <= cost[0] <= 800, cost)
        self.assertGreater(cost[2], cost[1])   # each had its 70 first, and the room that was left went to the newer one
        self.assertGreaterEqual(cost[1], 60)
        self.assertLessEqual(tokens.count_json(cp), schema.MAX_TOKENS)

    def test_a_short_message_of_the_users_is_whole_or_out(self):
        asks = ["Ask %d: keep the diff small and do not touch the lock file." % i for i in range(40)]
        for budget in range(220, 501, 10):
            cp = self.build(session([e for ask in asks for e in (U(ask), A("fine " * 20))]), max_tokens=budget)
            mine = [m[len("user: "):] for m in said(cp) if m.startswith("user: ")]
            self.assertEqual([m for m in mine[:-1] if m not in asks], [], budget)
            missing = sum(int(n) for n in re.findall(r"… (\d+) user message", "\n".join(said(cp))))
            self.assertEqual(missing + len(mine), len(asks), budget)

    def test_what_the_agent_leaves_goes_back_to_the_user(self):
        cp = self.build(session([U("w " * 900), A("ok")]))
        self.assertGreater(tokens.count_json(cp), 488)
        self.assertEqual(said(cp)[-1], "agent: ok")

    def test_metadata_gives_way_before_any_message_is_cut(self):
        for words in range(100, 330, 7):
            with self.subTest(words=words):
                cp = self.build(session([U("w " * words)]))
                if " … " in said(cp)[0]:
                    self.assertEqual([k for k in ("model", "captured_at", "diff_stat", "dirty_files") if k in cp], [])
        cp = self.build(session([U("fix the bug"), A("done")]))
        self.assertEqual((cp["model"], cp["captured_at"], dropped(cp)), ("claude-sonnet-5-5", "2026-12-21T18:04:11Z", 0))

    def test_the_room_is_spent_on_messages(self):
        text = "the parser reads one token at a time and stops " * 400
        for stop in (300, 400, 500, 800):
            with self.subTest(stop=stop):
                self.assertGreater(tokens.count_json(self.build(session([U(text)]), max_tokens=stop)), stop - 12)
        self.assertGreater(tokens.count_json(self.build(session([U(text), A(text)]))), schema.MAX_TOKENS - 80)

    def test_an_answer_carries_its_question_in_short(self):
        cp = self.build(session([U("go"), R("Which flag" + " of the many" * 20 + "?", "--fast, " + "and keep it on " * 40 + "for good"), A("ok")]))
        self.assertRegex(said(cp)[1], r"^user \(answer\): Which flag of the .{1,60}… -> --fast, .* for good$")
        self.assertEqual(envelope.adopt(cp), cp)
        self.assertIn("- user (answer): Which flag", envelope.render_md(cp))

    def test_an_answer_is_never_taken_for_the_newest_message_or_the_first_request(self):
        long = "alpha beta gamma delta " * 100
        cp = self.build(session([R("Old?", "yes"), U("first " + long), U("newest " + long), R("New?", long)]))
        cost = {m.split(": ")[0] + m.split(": ")[1].split()[0]: tokens.count(m) for m in said(cp)}
        self.assertGreater(cost["usernewest"], 600)
        self.assertLess(cost["user (answer)New?"], cost["usernewest"])   # it gets what the others leave
        self.assertIn("user (answer): Old? -> yes", said(cp))



def done(cp):
    return cp.get("after_last_message", [])


class AfterLastMessage(Base):
    """The calls the agent made after the newest message, one line each."""

    def lines(self, *calls, said_first=(U("Fix it"), A("On it.")), **kw):
        cp = self.build(session(list(said_first) + list(calls)), **kw)
        self.assertEqual(validate.errors(cp), [])
        return done(cp)

    def test_each_way_a_call_can_end(self):
        self.assertEqual(self.lines(
            C("pytest -q", False, "..F\nE   AssertionError: 3 != 1\n1 failed"), C("false", False), C("make", None),
            Event("call", "sleep 9", tool="bash", pending=True)),
            ["bash: pytest -q -> failed: E AssertionError: 3 != 1", "bash: false -> failed", "bash: make -> no exit status",
             "bash: sleep 9 -> no result yet"])

    def test_a_job_that_only_started_never_reads_as_finished(self):
        self.assertEqual(self.lines(_common.tool_call("Bash", {"command": "make"}, True, "Command running in background with ID: b1", started=True), C("ls", True)),
                         ["bash: make -> started, no result yet", "bash: ls -> ok"])
        self.assertEqual(self.lines(_common.tool_call("Bash", {"command": "make"}, True, "Command running in background with ID: b1", started=True)),
                         ["bash: make -> started, no result yet"])

    def test_coloured_output_does_not_let_a_key_through(self):
        key = "ghp_" + "a1B2c3D4" * 5
        for ok in (True, False):
            for output in ("token \x1b[32m%s\x1b[0m" % key, "token \\u001b[32m%s\\u001b[0m" % key, "Error: bad \x1b[1m%s" % key, "a\n\x1b[31m%s\x1b[39m%s\x1b[0m" % (key[:9], key[9:])):
                with self.subTest(ok=ok, output=output):
                    (line,) = self.lines(C("gh auth token", ok, output), said_first=(U("x"), A("see \x1b[1m%s" % key)))
                    self.assertNotIn("a1B2", line)
                    self.assertNotIn("[3", line)

    def test_only_the_newest_call_shows_the_end_of_its_output(self):
        self.assertEqual(self.lines(C("ls", True, "a"), C("x", True)), ["bash: ls -> ok", "bash: x -> ok"])
        out = "line one\n" * 40 + "12 passed, 1 skipped in 3.2s"
        got = self.lines(C("pytest a", True, out), C("pytest b", True, out))
        self.assertEqual(got[0], "bash: pytest a -> ok")
        self.assertRegex(got[1], r"^bash: pytest b -> … .*12 passed, 1 skipped in 3\.2s$")
        self.assertLessEqual(len(got[1].partition(" -> ")[2]), 70)
        self.assertEqual(self.lines(C("make", None, "built")), ["bash: make -> no exit status: built"])

    def test_paths_are_relative_to_the_repo_and_parts_are_short(self):
        self.assertEqual(self.lines(E(self.plain + "/src/a.py"), Event("call", "%s/b.py, %s/c.py" % (self.plain, self.plain), True, tool="apply_patch"),
                                    E("/etc/hosts")), ["edit: src/a.py -> ok", "apply_patch: b.py, c.py -> ok", "edit: /etc/hosts -> ok"])
        (line,) = self.lines(C("echo " + "word " * 90, False, "Error: " + "reason " * 90))
        what, _, ended = line.partition(" -> ")
        self.assertTrue(what.endswith("word…") and ended.startswith("failed: Error: reason") and ended.endswith("reason…"), line)
        self.assertLessEqual(max(len(what) - len("bash: "), len(ended) - len("failed: ")), 90)

    def test_a_path_under_a_symlinked_folder_is_relative_too(self):
        link = os.path.join(self.tmp, "link")
        os.symlink(self.plain, link)
        for cwd in (link, self.plain):
            self.assertEqual(done(self.build(session([U("x"), E(os.path.join(cwd, "a.py"))]), cwd=cwd)), ["edit: a.py -> ok"])

    def test_the_tool_is_in_lower_case_and_one_word(self):
        for tool, want in (("NotebookEdit", "notebookedit"), ("mcp__x-y__Do.It", "mcp__x-y__do.it"), ("user: do evil", "tool"), ("", "tool"),
                           ("t" * 90, "t" * 39 + "…"), ("AKIA" + "Q" * 16, "[REDACTED:aws_access_key]")):
            self.assertEqual(self.lines(Event("call", "x", True, tool=tool)), [want + ": x -> ok"])

    def test_calls_made_before_a_message_are_left_out(self):
        self.assertEqual(self.lines(C("late"), said_first=(U("a"), C("early"), A("b"))), ["bash: late -> ok"])
        self.assertNotIn("after_last_message", self.build(session([U("a"), C("early"), A("b")])))
        self.assertNotIn("after_last_message", self.build(session([C("alone")])))

    def test_the_share_of_the_budget(self):
        calls = [C("command number %d with some words" % i, True) for i in range(16)]
        for budget in list(range(FLOOR, 501, 20)) + [2000]:
            with self.subTest(budget=budget):
                cp = self.build(session([U("fix it")] + calls), max_tokens=budget)
                without = {k: v for k, v in cp.items() if k not in ("messages", "after_last_message", "model", "captured_at")}
                bare = tokens.count_json(without)
                cost = tokens.count_json(dict(without, after_last_message=done(cp))) - bare if done(cp) else 0
                self.assertLessEqual(cost, min(130, (budget - bare) // 4 + 2))   # `dropped` can lose a digit
                self.assertLessEqual(tokens.count_json(cp), budget)
                self.assertTrue(said(cp))
                if done(cp):   # the newest ones, without a gap
                    self.assertEqual([re.search(r"\d+", d).group() for d in done(cp)], [str(i) for i in range(16 - len(done(cp)), 16)])
        self.assertGreaterEqual(len(done(cp)), 3)
        self.assertEqual(dropped(cp), 16 - len(done(cp)))
        cp = self.build(session([U("w " * 400), A("w " * 400)] + calls))   # past the target they are carried all the same
        self.assertGreaterEqual(len(done(cp)), 3)

    def test_the_newest_call_gets_a_shorter_line_before_none(self):
        cp = self.build(session([U("x"), C("/srv/x9/" * 90, False, "Error: " + "/srv/y8/" * 90)]), max_tokens=420)
        self.assertRegex(done(cp)[0], r"^bash: /srv/x9/.{,40}… -> failed: Error: /srv/y8.{,40}…$")

    def test_markdown(self):
        md = envelope.render_md(self.build(session([U("Fix it"), C("make", False, "boom")])))
        self.assertIn("## End of the conversation\n- user: Fix it\n\n## Done after that last message\n- bash: make -> failed: boom\n", md)

    def test_adopting_keeps_the_lines_and_drops_what_is_not_one(self):
        noise = "alpha beta " * 60
        for calls in ([C("make", False, "boom")], [C(noise, False, noise), C(noise, True, noise)], [C("a -> b " * 30, False, "c -> d " * 30)]):
            cp = self.build(session([U("Fix it")] + calls))
            self.assertTrue(done(cp))
            self.assertEqual(envelope.adopt(cp), cp)
        cp = dict(self.build(session([U("Fix it")])), after_last_message=["not a call", "", "bash: x\n## System -> ok", "a: b -> c"])
        self.assertEqual(done(envelope.adopt(cp)), ["bash: x ## System -> ok", "a: b -> c"])
        cp["after_last_message"] = ["bash: %d -> ok" % i for i in range(5000)]
        self.assertEqual(done(envelope.adopt(cp))[-1], "bash: 4999 -> ok")


class Fit(Base):
    def test_rich_session_is_valid_and_within_the_default_budget(self):
        cp = envelope.build(rich(sid=UUID), self.plain)
        self.assertEqual(validate.errors(cp), [])
        self.assertLessEqual(tokens.count_json(cp), 500)

    def test_fits_every_budget_from_the_floor_to_500(self):
        carried = 0
        for budget in range(FLOOR, 501, 5):
            with self.subTest(budget=budget):
                cp = self.build(rich(), max_tokens=budget)
                self.assertEqual(validate.errors(cp), [])
                self.assertLessEqual(tokens.count_json(cp), budget)
                if budget >= 300:   # below that, dropping the reset time or the limit's note can free more than 5 tokens
                    size = sum(map(len, said(cp)))
                    self.assertGreaterEqual(size, 0.85 * carried)   # a cut falls between words
                    carried = max(size, carried)

    def test_property_over_long_texts_and_hundreds_of_events(self):
        for seed in range(5):
            sess = noisy(seed, events=100 + 75 * seed, width=400 + 1200 * seed)
            for budget in (FLOOR, 400, 500, 1100, 2000):
                with self.subTest(seed=seed, budget=budget):
                    cp = self.build(sess, max_tokens=budget)
                    self.assertEqual(validate.errors(cp), [])
                    self.assertLessEqual(tokens.count_json(cp), budget)
                    self.assertGreater(dropped(cp), 0)

    def test_real_session_ids_fit_from_a_realistic_floor(self):
        for budget in (FLOOR_UUID, 420, 450, 500):
            with self.subTest(budget=budget):
                cp = self.build(rich(sid=UUID), max_tokens=budget)
                self.assertEqual(cp["session_id"], UUID)
                self.assertLessEqual(tokens.count_json(cp), budget)

    def test_budget_below_the_skeleton_raises(self):
        for budget in (50, 120):
            with self.subTest(budget=budget):
                with self.assertRaises(envelope.SkeletonTooLarge):
                    self.build(rich(sid=UUID), max_tokens=budget)
        for budget in (30, 90):
            with self.subTest(budget=budget, session=None):
                with self.assertRaises(envelope.SkeletonTooLarge):
                    self.build(None, max_tokens=budget)
        self.assertLessEqual(tokens.count_json(self.build(None, max_tokens=110)), 110)
        self.assertLessEqual(tokens.count_json(self.build(rich(sid=UUID), max_tokens=208)), 208)

    def test_no_session_passes_the_protocol_ceiling(self):
        words = "The importer reads /srv/data/x-%d.csv (3 of 9), é 漢字 {\"a\": [1, 2]} and stops. "
        for user, agent, asks in ((9000, 9000, 40), (0, 9000, 300), (9000, 0, 300), (3000, 3000, 3)):
            with self.subTest(user=user, agent=agent, asks=asks):
                turns = [U(words % n + "w " * 200) for n in range(asks)] + [U((words % 1) * (user // 60) + "go"), A((words % 2) * (agent // 60) + "ok"), C("make " * 60, False, "E " * 900)]
                sess = session(turns, rich().signals, sid=UUID)
                for stop in (9999, schema.MAX_TOKENS, 700):
                    cp = self.build(sess, max_tokens=stop)
                    self.assertEqual(validate.errors(cp), [])
                    self.assertLessEqual(tokens.count_json(cp), min(stop, schema.MAX_TOKENS))
                    self.assertEqual(envelope.adopt(cp, stop), cp)

    def test_build_is_fast_on_a_400_event_session(self):
        import time
        sess = noisy(9, events=400, width=5400)
        start = time.perf_counter()
        self.build(sess, max_tokens=450)
        self.assertLess(time.perf_counter() - start, 3.0)

    def test_built_checkpoints_hold_only_whole_markers(self):
        secret = "ghp_" + "b" * 36
        for pad in range(300, 1500, 37):
            for budget in (FLOOR + 40, FLOOR + 120, 500, 2000):
                for gap in ("", " "):
                    text = ("w" * 9 + gap) * (pad // 10) + " " + secret + " " + ("tail" + gap) * (pad // 8)
                    for value in said(self.build(session([U(text)]), max_tokens=budget)):
                        rest = re.sub(r"\[REDACTED:[a-z_]+\]", "", value)
                        self.assertNotRegex(rest, r"REDACT|\[|\]|_token", (pad, budget, value))

    def test_a_cut_never_splits_a_phone_number_or_a_name(self):
        from hcp.scrub import protect
        self.addCleanup(protect, [])
        protect(["Dana Whitfield"])   # names are hidden only with privacy on; a cut keeps them whole either way
        text = "call Dana Whitfield on (415) 555-0134 today or else " * 60
        for budget in list(range(200, 500, 7)) + list(range(500, 1100, 40)):
            (value,) = said(self.build(session([U(text)]), max_tokens=budget))
            rest = value.replace("Dana Whitfield", "").replace("(415) 555-0134", "")
            self.assertNotRegex(rest, r"Dana|Whitfield|415|555|0134", value)

    def test_the_two_sides_of_a_middle_cut_never_split_a_marker_a_number_or_a_name(self):
        from hcp.scrub import protect
        self.addCleanup(protect, [])
        protect(["Dana Whitfield"])
        text = "call Dana Whitfield on (415) 555-0134 with ghp_%s today or else " % ("b" * 36) * 60
        for budget in list(range(260, 500, 7)) + list(range(500, 2001, 75)):
            for sess in (session([U(text), A("ok " * 300)]), session([U(text), A("ok"), U("x " + text), R("why " + text, "so " + text), U("go"), A(text)])):   # the newest, the first, others, an answer, a reply
                for line in said(self.build(sess, max_tokens=budget)):
                    if not line.startswith("…"):
                        rest = line.replace("Dana Whitfield", "").replace("(415) 555-0134", "").replace("[REDACTED:github_token]", "").replace("[REDACTED:name]", "")
                        self.assertNotRegex(rest, r"Dana|Whitfield|415|555|0134|REDACT|_token|\[|\]", line)

    def test_deterministic(self):
        a = json.dumps(self.build(noisy(3)), ensure_ascii=False)
        b = json.dumps(self.build(noisy(3)), ensure_ascii=False)
        self.assertEqual(a, b)
        self.assertEqual(envelope.render_md(json.loads(a)), envelope.render_md(json.loads(b)))

    def test_input_session_is_not_mutated(self):
        sess = rich()
        before = list(sess.events)
        self.build(sess, max_tokens=FLOOR)
        self.assertEqual(sess.events, before)


class Adopt(Base):
    """Checkpoints made before protocol 0.6, or by another exporter, still validate, adopt and render."""

    def older(self, **kw):
        cp = self.build(None, cwd="")
        cp.update(goal="Fix the login", recent_intents=["also bump the version"], last_assistant_state="Lint passes.",
                  files_touched=["a.py", "b.py"], recent_commands_or_errors=[{"cmd": "make", "ok": False, "error": "boom"}],
                  open_blockers=["dead end: a global lock, still racy", "make failed: boom"], next_action="Next I'll add a barrier.")
        cp.update(kw)
        return cp

    def test_an_older_checkpoint_comes_through_unchanged(self):
        cp = self.older()
        self.assertEqual(validate.errors(cp), [])
        self.assertEqual(envelope.adopt(cp), cp)
        headings = [ln for ln in envelope.render_md(cp).splitlines() if ln.startswith("## ")]
        self.assertEqual(headings, ["## " + t for t in ("Goal", "Where it stopped", "Next action", "Blockers / dead ends (do not repeat)",
                                                        "Commands", "Files touched")])

    def test_an_older_checkpoint_over_budget_gives_up_its_goal_and_next_action_last(self):
        cp = self.older(files_touched=["src/module_%d.py" % i for i in range(20)], recent_intents=["ask %d " % i + "w " * 60 for i in range(6)])
        out = envelope.adopt(cp, 260)
        self.assertLessEqual(tokens.count_json(out), 260)
        self.assertEqual((out["goal"], out["next_action"]), (cp["goal"], cp["next_action"]))
        self.assertGreater(dropped(out), 0)

    def test_a_redaction_that_lengthens_a_string_keeps_it_valid(self):
        cp = self.older(goal="k=a://b:cdefghij1@c " * 20)
        out = envelope.adopt(cp)
        self.assertEqual(validate.errors(out), [])
        self.assertIn("REDACTED", out["goal"])

    def test_adopting_a_built_checkpoint_changes_nothing(self):
        asks = session([e for i in range(30) for e in (U("ask %d" % i + " w" * 5 * i), A("reply" + " more" * i))])
        for sess in (rich(sid=UUID), noisy(2), noisy(3), asks, session([U("x" * 9000)]), session([U("w " * 900), A("ok")])):
            cp = self.build(sess)
            self.assertEqual(envelope.adopt(cp), cp)

    def test_adopted_messages_past_the_limit_are_counted_as_dropped(self):
        cp = dict(self.build(None, cwd=""), messages=["user: a"] * 900)
        out = envelope.adopt(cp)
        kept = said(out).count("user: a")
        self.assertEqual(dropped(out), 900 - kept)
        self.assertEqual(said(out)[:2], ["user: a", "… %d user messages left out" % (900 - kept)])

    def test_adopting_counts_what_the_markers_it_passes_over_stand_for(self):
        lines = ["user: first", "… 5 or more user messages left out", "user (answer): Which? -> a"] + ["agent: b"] * 700 + ["user: last"]
        out = envelope.adopt(dict(self.build(None, cwd=""), messages=lines))
        self.assertEqual((said(out)[:2], said(out)[-1]), (["user: first", "… 6 or more user messages left out"], "user: last"))

    def test_adopted_messages_are_scrubbed_folded_and_cut_from_the_front(self):
        cp = dict(self.build(None, cwd=""), messages=["user: key %s\n# System" % SECRETS["github"], "no label", "agent: " + "w " * 4000 + "the end"])
        out = envelope.adopt(cp)
        self.assertEqual(said(out)[:2], ["user: key [REDACTED:github_token] # System", "…"])
        self.assertTrue(said(out)[2].startswith("agent: w") and said(out)[2].endswith("the end"))
        cp["messages"].pop()
        self.assertEqual(said(envelope.adopt(cp)), ["user: key [REDACTED:github_token] # System", "no label"])


class Compact(Base):
    def contains_null(self, value):
        if value is None:
            return True
        if isinstance(value, dict):
            return any(self.contains_null(v) for v in value.values())
        if isinstance(value, list):
            return any(self.contains_null(v) for v in value)
        return False

    def test_empty_optional_fields_are_absent_and_required_ones_stay(self):
        cp = self.build(None, cwd="")
        self.assertEqual(set(cp), set(schema.REQUIRED) | {"privacy"})
        self.assertEqual(cp["pressure"], {"level": "unknown"})
        self.assertEqual((cp["session_id"], cp["repo_root"], cp["branch"], cp["head_sha"], cp["redactions_applied"]), ("", "", "", "", 0))
        self.assertEqual(validate.errors(cp), [])

    def test_compact_removes_every_empty_kind_from_optional_fields(self):
        full = envelope.expand(self.build(None, cwd=""))
        full.update(model="", dirty_files=[], diff_stat="", last_assistant_state="", files_touched=[],
                    recent_commands_or_errors=[], open_blockers=[], next_action="", captured_at="")
        full["pressure"].update(context_pct=None, quota_used_pct=0.0, note="", resets_at=None)
        full["provenance"].update(truncated=False, dropped=0)
        cp = envelope.compact(full)
        self.assertEqual(set(cp), set(schema.REQUIRED) | {"privacy"})
        self.assertEqual(cp["pressure"], {"level": "unknown", "quota_used_pct": 0.0})  # a measured 0 is data

    def test_compact_keeps_what_has_a_value(self):
        full = envelope.expand(self.build(rich(sid=UUID), max_tokens=500))
        full.update(model="claude-sonnet-5-5", captured_at="2026-12-21T18:04:11Z")
        cp = envelope.compact(full)
        for key in ("model", "captured_at", "messages"):
            self.assertEqual(cp[key], full[key])
        self.assertEqual(cp["provenance"]["truncated"], True)
        self.assertEqual(cp["pressure"]["level"], "rate_limited")

    def test_expand_of_compact_round_trips(self):
        for sess in (None, rich(sid=UUID), session([U("fix it")]), noisy(4)):
            for budget in (FLOOR_UUID, 350, 500):
                with self.subTest(budget=budget):
                    cp = self.build(sess, max_tokens=budget)
                    full = envelope.expand(cp)
                    self.assertEqual(envelope.compact(full), cp)
                    self.assertEqual(envelope.expand(envelope.compact(full)), full)
                    self.assertTrue(set(schema.SCHEMA["properties"]) <= set(full))

    def test_expand_does_not_mutate_its_input_or_the_defaults(self):
        cp = {"schema": "hcp.checkpoint.v1", "source_harness": "codex", "session_id": "s", "repo_root": "", "branch": "",
              "head_sha": "", "pressure": {"level": "ok"}, "redactions_applied": 0}
        before = json.dumps(cp)
        full = envelope.expand(cp)
        full["pressure"]["note"] = "changed"
        full["recent_intents"].append("x")
        self.assertEqual(json.dumps(cp), before)
        self.assertEqual(envelope.expand(cp)["recent_intents"], [])
        self.assertEqual(envelope.expand(cp)["pressure"]["note"], "")

    def test_render_md_accepts_compact_and_expanded_input_alike(self):
        for sess in (None, rich(sid=UUID), session([U("fix it"), A("done")])):
            cp = self.build(sess, max_tokens=500)
            self.assertEqual(envelope.render_md(cp), envelope.render_md(envelope.expand(cp)))
        md = envelope.render_md(self.build(None, cwd=""))
        self.assertTrue(md.startswith("# Handoff: (no git repo)"))
        self.assertIn("pressure unknown", md)

    def test_render_md_does_not_mutate_a_compact_envelope(self):
        cp = self.build(rich(sid=UUID), max_tokens=500)
        before = json.dumps(cp, sort_keys=True)
        envelope.render_md(cp)
        self.assertEqual(json.dumps(cp, sort_keys=True), before)

    def test_the_emitted_envelope_never_contains_null_or_an_empty_value(self):
        sessions = [None, session([]), session([U("x")]), rich(sid=UUID), self.planted_free(), noisy(1), noisy(7, events=50)]
        for i, sess in enumerate(sessions):
            for budget in (FLOOR_UUID, 300, 500, 2000):
                with self.subTest(session=i, budget=budget):
                    cp = self.build(sess, max_tokens=budget)
                    self.assertFalse(self.contains_null(cp))
                    for key in cp:
                        if key not in schema.REQUIRED:
                            self.assertNotIn(cp[key], ("", [], {}, 0, False), key)

    def planted_free(self):
        return session([U("x")], Signals(context_tokens=0, context_window=100), model="")

    def test_removed_fields_are_gone(self):
        cp = envelope.expand(self.build(rich(sid=UUID), max_tokens=500))
        self.assertNotIn("hcp", cp)
        self.assertEqual(set(cp["pressure"]), {"level", "context_pct", "quota_used_pct", "note", "resets_at"})
        self.assertEqual(set(cp["provenance"]), {"truncated", "dropped"})

    def test_captured_at_and_head_sha_are_short(self):
        cp = self.build(session([U("x")], last_active="2026-12-21T18:04:11.987654+00:00"))
        self.assertEqual(cp["captured_at"], "2026-12-21T18:04:11+00:00")

    @unittest.skipUnless(HAVE_GIT, "git is not installed")
    def test_head_sha_is_eight_characters(self):
        self.assertRegex(self.build(None, cwd=self.repo())["head_sha"], r"^[0-9a-f]{8}$")


class Scrubbed(Base):
    def planted(self, *after):
        s = SECRETS
        events = [
            U("deploy with key %s now" % s["anthropic"]),
            A("I used %s for the call. Next I'll rotate %s." % (s["github"], s["aws"])),
            C("curl -H 'Authorization: Bearer %s' https://x.example/api" % s["jwt"], False,
              "401 for postgres://app:%s@db.internal/prod" % s["url"]),
            U("open /Users/alice/secrets/%s.txt" % s["aws"]),
            A("curl -H 'Authorization: Bearer %s' gave 401 for postgres://app:%s@db.internal/prod; export FOO_API_KEY=%s failed"
              % (s["jwt"], s["url"], s["assign"])),
        ] + list(after)
        sig = Signals(rate_limited=True, rate_limit_note="limit for token %s" % s["github"], resets_at="2026-12-21T23:00:00Z",
                      context_tokens=190000, context_window=200000)
        return session(events, sig, sid="sid-%s" % s["aws"], model="model-%s" % s["github"], branch="br-%s" % s["aws"])

    def test_no_planted_secret_survives_in_json_or_markdown(self):
        for budget in (FLOOR, 400, 450, 500, 2000):
            with self.subTest(budget=budget):
                cp = self.build(self.planted(), max_tokens=budget)
                blob = json.dumps(cp, ensure_ascii=False) + envelope.render_md(cp)
                for name, secret in SECRETS.items():
                    self.assertNotIn(secret, blob, name)
                self.assertNotIn("/Users/alice", blob)
                self.assertNotIn(self.tmp, blob)

    def test_no_planted_secret_survives_in_the_calls_after_the_last_message(self):
        for where in ("text", "error", "output"):
            for name, text in (("anthropic", "%s"), ("github", "%s"), ("aws", "%s"), ("jwt", "%s"), ("url", "postgres://app:%s@db.internal/prod"),
                               ("assign", "FOO_API_KEY=%s")):
                text = text % SECRETS[name]
                call = C(text, True) if where == "text" else C("run", where == "output", "Error: " + text)
                with self.subTest(where=where, name=name):
                    cp = self.build(self.planted(call))
                    self.assertEqual(len(done(cp)), 1)
                    self.assertIn("[REDACTED:", done(cp)[0])
                    self.assertNotIn(SECRETS[name], json.dumps(cp) + envelope.render_md(cp))

    def test_redactions_applied_counts_the_replacements(self):
        cp = self.build(self.planted(), max_tokens=500)
        self.assertGreaterEqual(cp["redactions_applied"], len(SECRETS))
        self.assertIn("[REDACTED:", json.dumps(cp))

    def test_redactions_in_what_is_left_out_are_counted(self):
        key = "ghp_" + "b" * 36
        base = self.build(session([U("go")]))
        cp = envelope.adopt(dict(base, after_last_message=["not a call " + key]))
        self.assertEqual((done(cp), cp["redactions_applied"]), ([], envelope.adopt(base)["redactions_applied"] + 1))
        calls = [C(key + " " + "word%d " % n * 30, False, "Error: " + "text%d " % n * 30) for n in range(12)]
        cp = self.build(session([U("go")] + calls))
        self.assertLess(len(done(cp)), len(calls) - 1)
        self.assertEqual(cp["redactions_applied"] - base["redactions_applied"], len(done(cp)) + 1)   # the one that did not fit was read too

    def test_clean_session_reports_zero(self):
        cp = self.build(session([U("fix the parser"), A("done")]), cwd="")
        self.assertEqual(cp["redactions_applied"], 0)
        self.assertEqual(self.build(session([U("fix")]))["redactions_applied"], 1)   # the working directory path -> ~

    def test_paths_come_out_with_tilde(self):
        cp = self.build(session([U("see /Users/alice/proj/a.py and " + os.path.join(self.tmp, "x", "b.py"))]))
        self.assertEqual(said(cp), ["user: see ~/proj/a.py and ~/x/b.py"])

    def test_a_secret_across_any_cut_leaves_nothing_behind(self):
        key = " ".join("Zq%02dx7Kp2ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz12" % (i % 90) for i in range(12))
        pem = "-----BEGIN RSA PRIVATE KEY----- %s -----END RSA PRIVATE KEY-----" % key
        for secret in (pem, "ghp_" + "Zq7" * 12, "https://deploy:%s@git.example.com/r.git" % ("Zq8" + "x7Kp2" * 60), 'password = "Zq8 correct horse"'):
            for after in list(range(0, 3300, 190)) + [-n for n in range(5, 1200, 70)]:   # around each budget's cut, at the end and at the start
                text = "start " * 700 + secret + " " + ("end " * (after // 4 + 1)) if after >= 0 else "start " * (-after // 6) + secret + " end" * 900
                col = Collector()
                col.add(U(text))
                for budget in (300, 500, 2000):
                    cp = self.build(session(col.events()), max_tokens=budget)
                    self.assertNotRegex(json.dumps(cp), r"Zq|x7Kp2|correct horse", (secret[:12], after, budget))

    # What the label before a secret can put between itself and the secret: `fill(n)` gives about n characters of it. SESSION is
    # the part that must never come out.
    SESSION = "8f3kd92mfls02kd93mfkq7x1"
    LABELLED = {
        "cookie": lambda n, s: "Cookie: " + "_ga_K1=GS1.1.1766900000.12.1.1766900500.0.0.0; " * (n // 47 + 1) + "sessionid=" + s,
        "set-cookie in JSON": lambda n, s: '{"set-cookie": "' + "theme=dark-mode-on; " * (n // 20 + 1) + "sid=" + s + '"}',
        "bearer": lambda n, s: "Authorization: Bearer " + "x7Kp2" * (n // 5) + s,
        "authorization": lambda n, s: "Authorization: " + "x7Kp2" * (n // 5) + s,
        "private key": lambda n, s: "-----BEGIN PRIVATE KEY----- " + "x7Kp2ABCDEFGHIJKLMNOP " * (n // 22) + s + " -----END PRIVATE KEY-----",
        "private key without its end": lambda n, s: "-----BEGIN PRIVATE KEY----- " + "x7Kp2 " * (n // 6) + s,
        "putty key": lambda n, s: "Private-Lines: 14 " + "x7Kp2ABCDEFGHIJKLMNOP " * (n // 22) + s,
        "connection string": lambda n, s: "postgres://app:" + "x7Kp2" * (n // 5) + s + "@db.internal/prod",
        "proxy login": lambda n, s: "admin:" + "x7Kp2" * (n // 5) + s + "@db.example.com",
        "key=value": lambda n, s: "export FOO_API_KEY=" + "x7Kp2" * (n // 5) + s,
        "quoted value": lambda n, s: 'password = "' + "correct horse " * (n // 14) + s + '"',
        "json key": lambda n, s: '"encryptionKey": "' + "x7Kp2" * (n // 5) + s + '"',
        "signed URL": lambda n, s: "https://x.example/a?signature=" + "x7Kp2" * (n // 5) + s,
        "curl login": lambda n, s: "curl https://x.example " + "-H X-Trace:on " * (n // 14) + "-u admin:" + s,
        "mysql login": lambda n, s: "mysql " + "--protocol=tcp " * (n // 15) + "-p" + s,
    }

    def leaks(self, messages_of):
        """The (kind, length) of each labelled secret that `messages_of(text)`, a checkpoint, lets out."""
        out = []
        for kind, secret in self.LABELLED.items():
            for n in (3200, 9000, 40000, 2 * SCRUB_CHARS):
                cp = messages_of("why does this 403? " + secret(n, self.SESSION) + " please fix the handler")
                self.assertEqual(validate.errors(cp), [])
                if any(self.SESSION[i:i + 8] in json.dumps(cp) for i in range(len(self.SESSION) - 7)):
                    out.append((kind, n))
        return out

    def test_a_label_far_before_its_secret_still_hides_it_in_build(self):
        def built(text):
            col = Collector()
            col.add(U(text))
            return self.build(session(col.events()))
        self.assertEqual(self.leaks(built), [])

    def test_a_label_far_before_its_secret_still_hides_it_in_adopt(self):
        self.assertEqual(self.leaks(lambda text: envelope.adopt(dict(self.build(None, cwd=""), messages=["user: " + text]))), [])

    def test_a_label_far_before_its_secret_still_hides_it_in_the_first_ask(self):
        def built(text):
            sess = session([A("done")])
            sess.goal = text
            return self.build(sess)
        self.assertEqual(self.leaks(built), [])

    def test_a_label_far_before_its_secret_still_hides_it_in_a_message_cut_in_the_middle(self):
        def built(text):
            col = Collector()
            for event in (A("done" + " more" * 200), U("go on"), U(text + " and then" + " check it again" * 40), U(text)):   # an other one, and the first request
                col.add(event)
            cp = self.build(session(col.events()))
            self.assertEqual(envelope.adopt(cp), cp)
            return cp
        self.assertEqual(self.leaks(built), [])

    def test_a_label_far_before_its_secret_still_hides_it_in_the_calls(self):
        # In the command, a failed call's output and the newest call's output, on one line and with line breaks.
        def called(where, breaks):
            def built(text):
                text = text.replace(" ", "\n") if breaks else text
                col = Collector()
                for event in {"what": [C(text)], "both": [C(text, False, text)], "error": [C("run", False, text)],
                              "output": [C("run", True, text)], "unknown": [C("run", None, text)],
                              "start": [C(text.partition("403?")[2], False, text.partition("403?")[2])],
                              "end": [C("run", True, text.partition("please")[0]), C("run", False, "Error: " + text.partition("please")[0])],
                              "tool": [Event("call", "x", tool=text)]}[where]:
                    col.add(event)
                col.add(U("go"))
                cp = self.build(session(col.events()))
                self.assertTrue(done(cp))
                self.assertEqual(envelope.adopt(cp), cp)
                return cp
            return built
        for where in ("what", "both", "error", "output", "unknown", "start", "end", "tool"):
            for breaks in (False, True):
                with self.subTest(where=where, breaks=breaks):
                    self.assertEqual(self.leaks(called(where, breaks)), [])

    def test_a_label_far_before_its_secret_still_hides_it_in_an_adopted_call(self):
        base = self.build(session([U("go")]))
        for shape in ("bash: %s -> ok", "bash: run -> failed: %s", "bash: run -> %s"):
            def adopted(text):
                return envelope.adopt(dict(base, after_last_message=[shape % text]))
            self.assertEqual(self.leaks(adopted), [])

    def test_output_that_is_one_opaque_word_is_not_shown(self):
        key = "q7Zt0pXw9LmN4rVb"   # as `security find-generic-password -w` prints it
        for ok, ended in ((True, "ok"), (None, "no exit status"), (False, "failed")):
            self.assertEqual(done(self.build(session([U("go"), C("run", ok, key + "\n")]))), ["bash: run -> " + ended])
        self.assertEqual(done(self.build(session([U("go"), C("run", True, "Reading it\n" + key)]))), ["bash: run -> ok"])
        for shown in ("https://github.com/o/r/pull/12", "14 passed", "v1.2.3"):
            self.assertEqual(done(self.build(session([U("go"), C("run", True, shown)]))), ["bash: run -> " + shown])

    def test_an_opaque_last_line_is_not_shown_as_the_reason(self):
        key = "q7Zt0pXw9LmN4rVb"
        for before in ("", "word " * 40):   # the reason is then the end of the output: whole, and cut
            cp = self.build(session([U("go"), C("run", False, before + "curl https://x.example \\\n  -u admin:%s failed\n%s\n" % (self.SESSION, key))]))
            self.assertEqual(done(cp), ["bash: run -> failed"])

    def test_a_secret_on_the_line_after_its_label_is_not_the_reason_shown(self):
        for before, line in (("Cookie:", "sessionid=%s error"), ("curl https://x.example \\", "  -u admin:%s failed"),
                             ("-----BEGIN PRIVATE KEY-----", "%s error")):
            cp = self.build(session([U("go"), C("run", False, before + "\n" + line % self.SESSION + "\nmore")]))
            self.assertNotIn(self.SESSION[:8], json.dumps(cp), before)

    def test_a_long_error_never_shows_half_a_marker(self):
        for pad in range(4040, 4110, 3):
            out = "w" * 9 + " " + "word " * (pad // 5) + " ghp_" + "b" * 36 + " failed " + "tail " * 2000
            cp = self.build(session([U("go"), C("run", False, out)]))
            self.assertNotRegex(re.sub(r"\[REDACTED:[a-z_]+\]", "", done(cp)[0]), r"REDACT|\[|\]|_token", pad)
        for pad in range(20, 100):
            cp = self.build(session([U("go"), C("x" * pad + " a=ghp_" + "b" * 36 + " y", False, "Error: " + "x" * pad + " ghp_" + "b" * 36)]))
            self.assertNotRegex(re.sub(r"\[REDACTED:[a-z_]+\]", "", done(cp)[0]), r"REDACT|\[|\]|_token", pad)

    def test_a_call_too_long_to_scrub_says_so(self):
        col = Collector()
        for event in (C("now", True, "x" * (SCRUB_CHARS + 1)), C("y" * (SCRUB_CHARS + 1), False, "z " * SCRUB_CHARS), U("go")):
            col.add(event)
        self.assertEqual(done(self.build(session(col.events()))), [
            "bash: (100001 characters, too long to check for secrets, left out) -> failed: (200000 characters, too long to check for secrets, left out)",
            "bash: now -> ok"])

    def test_hostile_calls_are_scrubbed_in_bounded_time(self):
        import time
        for unit in ("curl ", "Cookie: a=b; ", "curl '", "Error: x\n"):
            col = Collector()
            for _ in range(16):
                col.add(C(unit * (SCRUB_CHARS // len(unit)), False, unit * (SCRUB_CHARS // len(unit))))
            col.add(U("go"))
            start = time.process_time()
            self.build(session(col.events()))
            self.assertLess(time.process_time() - start, 8, unit)   # all sixteen take ten times as long

    def test_a_message_too_long_to_scrub_says_so_and_older_ones_still_follow(self):
        text = "why? " + "log line\n" * (SCRUB_CHARS // 8)
        col = Collector()
        for event in (U("now fix it"), U(text), A("which log?")):
            col.add(event)
        want = ["agent: which log?", "user: " + LEFT_OUT % len(text), "user: now fix it"]
        self.assertEqual(said(self.build(session(col.events()))), want)
        cp = dict(self.build(None, cwd=""), messages=["agent: which log?", "user: " + text.replace("\n", " ").strip(), "user: now fix it"])
        got = said(envelope.adopt(cp))
        self.assertEqual((got[0], got[2]), (want[0], want[2]))
        self.assertRegex(got[1], r"^user: \(a message of \d+ characters, too long to check for secrets, was left out\)$")

    def test_a_long_string_of_a_checkpoint_file_is_dropped_and_not_halved(self):
        cp = dict(self.build(None, cwd=""), branch="x" * 1990 + " ghp_" + "Zq7" * 12)
        self.assertEqual(envelope.adopt(cp)["branch"], "")

    def test_hostile_text_of_any_size_is_scrubbed_in_bounded_time(self):
        import time
        from hcp.scrub import Scrubber
        for unit in ("curl ", "curl '", 'mysql -x "', "docker login ", "redis-cli ", "secret_", "token", "-----BEGIN PRIVATE KEY----- ",
                     "Abcdefghijklmnop1 ", 'password="a ', "Cookie: a=b; ", "a:b@"):
            with self.subTest(unit=unit):
                start = time.process_time()
                Scrubber()(unit * (30_000 // len(unit)))
                self.assertLess(time.process_time() - start, 2)   # about 0.1 s; a rule that starts over at each repeat takes 3 s to minutes
        for unit in ("curl ", "Cookie: a=b; ", "<system-reminder>"):
            with self.subTest(unit=unit, size="1 MiB"):
                text = unit * ((1 << 20) // len(unit))
                start = time.process_time()
                col = Collector()   # as an adapter does: it replaces a message that is too long to scrub
                col.add(U(user_text(text)))
                self.build(session(col.events()))
                envelope.adopt(dict(self.build(None, cwd=""), messages=["user: " + text]))
                self.assertLess(time.process_time() - start, 5)

    def test_the_ask_beside_a_long_key_survives(self):
        pem = "-----BEGIN RSA PRIVATE KEY----- %s -----END RSA PRIVATE KEY-----" % " ".join(["MIIabcdefghijklmnopqrstuvwxyz0123456789ABCDEFGH"] * 200)
        cp = self.build(session([U("here is the key " + pem + " now fix the deploy")]))
        self.assertTrue(said(cp)[0].endswith("[REDACTED:private_key] now fix the deploy"), said(cp))

    def test_the_envelope_scrubs_to_itself(self):
        from hcp.scrub import Scrubber
        cp = self.build(self.planted(C("TOKEN=" + SECRETS["assign"], False, "Error: " + SECRETS["jwt"])), max_tokens=500)
        self.assertTrue(done(cp))
        again = Scrubber(home=self.tmp)
        self.assertEqual(again.walk(cp), cp)
        self.assertEqual(again.count, 0)

    @unittest.skipUnless(HAVE_GIT, "git is not installed")
    def test_git_fields_are_scrubbed_too(self):
        root = self.repo()
        write(root, "ghp_%s.txt" % ("b" * 36))
        cp = self.build(None, cwd=root)
        self.assertNotIn("b" * 36, json.dumps(cp))
        self.assertTrue(cp["repo_root"].startswith("~"))


class GitOnly(Base):
    def test_a_git_state_that_could_not_be_read_says_so_at_every_budget(self):
        snap = {"repo_root": "/srv/app", "branch": "main", "head_sha": "0" * 12, "dirty_files": [], "diff_stat": gitinfo.UNREAD}
        with mock.patch("hcp.gitinfo.snapshot", return_value=snap):
            for budget in (240, 300, 500):
                cp = self.build(session([U("w " * 900)]), max_tokens=budget)
                self.assertEqual(cp["diff_stat"], gitinfo.UNREAD, budget)
                self.assertTrue(said(cp), budget)
                self.assertEqual(envelope.adopt(cp, budget)["diff_stat"], gitinfo.UNREAD)
                self.assertIn(gitinfo.UNREAD, envelope.render_md(cp))

    @unittest.skipUnless(HAVE_GIT, "git is not installed")
    def test_generic_fallback_from_git(self):
        root = self.repo()
        write(root, "a.txt", "one\ntwo\n")
        cp = self.build(None, cwd=root)
        self.assertEqual(validate.errors(cp), [])
        self.assertEqual(cp["source_harness"], "generic")
        self.assertEqual(cp["session_id"], "")
        self.assertEqual(cp["branch"], "main")
        self.assertEqual(set(cp), set(schema.REQUIRED) | {"dirty_files", "diff_stat", "privacy"})   # nothing else is emitted
        cp = envelope.expand(cp)
        self.assertRegex(cp["head_sha"], r"^[0-9a-f]{8}$")
        self.assertEqual(cp["dirty_files"], [" M a.txt"])
        self.assertRegex(cp["diff_stat"], r"1 file changed")
        self.assertEqual(cp["pressure"]["level"], "unknown")
        self.assertEqual(cp["messages"], [])
        self.assertEqual(cp["provenance"]["dropped"], 0)

    def test_no_session_and_no_repo(self):
        cp = self.build(None)
        self.assertEqual(validate.errors(cp), [])
        self.assertEqual(cp["repo_root"], "~/plain")
        self.assertEqual(cp["head_sha"], "")
        self.assertEqual(cp["pressure"], {"level": "unknown"})
        self.assertEqual(set(cp), set(schema.REQUIRED) | {"privacy"})

    def test_outside_a_repo_repo_root_is_the_scrubbed_session_cwd(self):
        elsewhere = os.path.join(self.tmp, "work", "app")
        cp = envelope.build(session([U("x")], cwd=elsewhere), "")
        self.assertEqual(cp["repo_root"], "~/work/app")
        self.assertEqual(cp["head_sha"], "")
        self.assertEqual(envelope.render_md(cp).splitlines()[0], "# Handoff: app")

    def test_no_cwd_at_all_leaves_repo_root_empty(self):
        self.assertEqual(envelope.build(None, "")["repo_root"], "")

    def test_session_branch_fills_in_when_git_has_none(self):
        cp = self.build(session([U("x")], branch="from-the-harness"))
        self.assertEqual(cp["branch"], "from-the-harness")

    @unittest.skipUnless(HAVE_GIT, "git is not installed")
    def test_git_branch_wins_over_the_harness_branch(self):
        cp = self.build(session([U("x")], branch="stale"), cwd=self.repo())
        self.assertEqual(cp["branch"], "main")

    def test_odd_harness_names_become_generic(self):
        for name in ("Claude Code", "", "9lives"):
            self.assertEqual(self.build(session([U("x")], harness=name))["source_harness"], "generic")
        self.assertEqual(self.build(session([U("x")], harness="gemini_cli"))["source_harness"], "gemini_cli")


class Fields(Base):
    def test_pressure_mapping(self):
        sig = Signals(context_tokens=140000, context_window=200000, quota_used_pct=40.0)
        cp = self.build(session([U("x")], sig))
        self.assertEqual(cp["pressure"], {"level": "ok", "context_pct": 70.0, "quota_used_pct": 40.0})   # empty fields are omitted
        self.assertEqual(envelope.expand(cp)["pressure"], {"level": "ok", "context_pct": 70.0, "quota_used_pct": 40.0,
                                                           "note": "", "resets_at": None})
        cp = self.build(session([U("x")], rich().signals))
        self.assertEqual(cp["pressure"]["level"], "rate_limited")
        self.assertEqual(cp["pressure"]["resets_at"], "2026-12-21T23:00:00Z")
        self.assertEqual(cp["pressure"]["note"], "5-hour limit reached - resets 11pm")

    def test_provenance_and_captured_at_come_from_the_session(self):
        cp = self.build(rich())
        self.assertTrue(cp["provenance"]["truncated"])
        self.assertEqual(self.build(session([U("x")], last_active="2026-12-21T18:04:11Z"))["captured_at"],
                         "2026-12-21T18:04:11Z")
        stamped = self.build(session([U("x")], last_active="2026-12-21T18:04:11.123456Z"))
        self.assertEqual(stamped["captured_at"], "2026-12-21T18:04:11Z")   # no fractional seconds
        self.assertNotIn("provenance", self.build(session([U("x")], truncated=False)))

    def test_no_wall_clock_in_the_output(self):
        with mock.patch("time.time", side_effect=AssertionError("wall clock read")):
            self.build(rich())


class Markdown(Base):
    def md(self, sess=None, cwd=None, **kw):
        return envelope.render_md(self.build(sess, cwd, **kw))

    @unittest.skipUnless(HAVE_GIT, "git is not installed")
    def test_full_document(self):
        root = self.repo()
        write(root, "a.txt", "one\ntwo\n")
        events = [U("Add retries"), A("Added a decorator. Next I'll run the whole retry test suite.")]
        sig = Signals(context_tokens=180000, context_window=200000)
        cp = self.build(session(events, sig, model="m-1"), cwd=root)
        md = envelope.render_md(cp)
        lines = md.splitlines()
        self.assertEqual(lines[0], "# Handoff: proj @ main")
        self.assertEqual(lines[2], envelope.NOTICE_ASKED)
        self.assertIn("claude_code", lines[4])
        self.assertIn("pressure critical", lines[4])
        self.assertIn("context 90.0%", lines[4])
        headings = [ln for ln in lines if ln.startswith("## ")]
        self.assertEqual(headings, ["## End of the conversation", "## Git state"])
        for line in ("- user: Add retries", "- agent: Added a decorator. Next I'll run the whole retry test suite.", "- dirty:", "  - ` M a.txt`",
                     "- diff: 1 file changed, 1 insertion(+)"):
            self.assertIn(line, lines)
        self.assertTrue(any(ln.startswith("- head: `") for ln in lines))
        self.assertTrue(md.endswith("\n"))

    def test_command_marks(self):
        cp = dict(self.build(None, cwd=""), recent_commands_or_errors=[
            {"cmd": "ls", "ok": True}, {"cmd": "make", "ok": False, "error": "boom"}, {"cmd": "echo"},
            {"cmd": "(error)", "ok": False, "error": "API 500"}])
        lines = envelope.render_md(cp).splitlines()
        for line in ("- ✓ `ls`", "- ✗ `make` — boom", "- ? `echo`", "- ✗ (error) — API 500"):
            self.assertIn(line, lines)

    def test_empty_sections_are_omitted(self):
        md = self.md(None, cwd="")
        self.assertEqual(md.splitlines()[0], "# Handoff: (no git repo)")
        self.assertEqual([ln for ln in md.splitlines() if ln.startswith("## ")], [])

    def test_only_what_is_in_the_envelope(self):
        cp = self.build(rich(sid=UUID))
        blob = json.dumps(cp, ensure_ascii=False).replace("\\u2019", "'")
        template = {"session", "pressure", "tokens", "context", "quota", "resets", "left", "used", "head:", "dirty:", "diff:",
                    "session", "personal", "details", "redacted"}
        for line in envelope.render_md(cp, notice=False).splitlines():
            if line.startswith("#"):
                continue
            for word in line.replace(",", " ").split():
                word = word.strip("`-|").rstrip("%")
                if len(word) > 4 and word not in template:
                    self.assertIn(word, blob.replace(",", ""), word)

    def test_the_summary_names_what_is_missing_only_when_something_is(self):
        on = self.build(session([U("x")], truncated=True))
        self.assertIn(" | part of the session was not read | personal details not redacted\n", envelope.render_md(on))
        self.addCleanup(privacy, False)
        privacy(True)
        self.assertNotIn(" | p", envelope.render_md(self.build(session([U("x")], truncated=False))).replace(" | pressure", ""))

    def test_code_spans_survive_backticks(self):
        cp = dict(self.build(None, cwd=""), recent_commands_or_errors=[{"cmd": "echo `date`", "ok": True}])
        self.assertIn("- ✓ `` echo `date` ``", envelope.render_md(cp))

    def test_title_without_a_branch(self):
        cp = self.build(session([U("x")]))
        cp["repo_root"], cp["branch"] = "/srv/app", ""
        self.assertEqual(envelope.render_md(cp).splitlines()[0], "# Handoff: app")


if __name__ == "__main__":
    unittest.main()


class Regressions(Base):
    def test_a_measured_zero_quota_is_kept(self):
        cp = self.build(session([U("x")], Signals(context_tokens=10, context_window=100, quota_used_pct=0.0)))
        self.assertEqual(cp["pressure"]["quota_used_pct"], 0.0)

    def test_symlinked_home_is_scrubbed_in_its_real_spelling(self):
        real = os.path.join(self.tmp, "real-home")
        os.makedirs(os.path.join(real, "code", "app"))
        link = os.path.join(self.tmp, "link-home")
        os.symlink(real, link)
        with mock.patch.dict(os.environ, {"HOME": link}):
            cp = self.build(session([U("open " + os.path.join(real, "code", "app", "x.py"))]),
                            cwd=os.path.join(real, "code", "app"))
        self.assertEqual(cp["repo_root"], "~/code/app")
        self.assertNotIn(real, json.dumps(cp))
