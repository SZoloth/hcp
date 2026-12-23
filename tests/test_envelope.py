import json
import os
import random
import re
import tempfile
import unittest
from unittest import mock

from hcp import envelope, schema, tokens, validate
from hcp.scrub import privacy
from hcp.model import Event, Ref, Session, Signals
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


def C(cmd, ok=True, detail=""):
    return Event("command", cmd, ok, detail)


def E(path):
    return Event("edit", path)


def X(text):
    return Event("error", text)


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
        X("429 rate_limit_error: this request would exceed your account's rate limit"),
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
        kind = rng.choice(["user", "assistant", "command", "command", "edit", "error"])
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


# The skeleton (required fields only, optional ones omitted) costs about 96 tokens by hcp.tokens.count_json;
# a session id and the pressure counters raise the floor to the values below.
FLOOR = 160          # budgets from here fit any session with a short id
BREADTH = 350        # room for three shortened intents above the floor
FLOOR_UUID = 210     # ... and one with a real UUID session id


class Fit(Base):
    def test_rich_session_is_valid_and_within_the_default_budget(self):
        cp = envelope.build(rich(sid=UUID), self.plain)
        self.assertEqual(validate.errors(cp), [])
        self.assertLessEqual(tokens.count_json(cp), 450)
        self.assertTrue(set(schema.REQUIRED) <= set(cp))
        order = list(schema.SCHEMA["properties"])
        self.assertEqual(list(cp), sorted(cp, key=order.index))   # keys come out in schema order
        # a rich session keeps the fields a resuming agent needs most: where it stopped, what to do
        # next and what not to repeat outlive the older asks
        for key in ("last_assistant_state", "next_action", "open_blockers"):
            self.assertIn(key, cp)

    def test_fits_every_budget_from_the_floor_to_500(self):
        previous = None
        for budget in range(FLOOR, 501, 5):
            with self.subTest(budget=budget):
                cp = self.build(rich(), max_tokens=budget)
                self.assertEqual(validate.errors(cp), [])
                self.assertLessEqual(tokens.count_json(cp), budget)
                if previous is not None:
                    self.assertLessEqual(dropped(cp), previous)
                previous = dropped(cp)

    def test_property_over_long_texts_and_hundreds_of_events(self):
        for seed in range(5):
            sess = noisy(seed, events=100 + 75 * seed, width=400 + 1200 * seed)
            for budget in (FLOOR, 400, 450, 500):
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

    def test_the_newest_edited_file_outlives_the_commands(self):
        for budget in range(300, 451, 10):
            with self.subTest(budget=budget):
                cp = envelope.build(rich(sid=UUID), self.plain, max_tokens=budget)
                if "recent_commands_or_errors" in cp:
                    self.assertTrue(cp["files_touched"][-1].endswith("tests/test_client.py"))

    def test_an_ask_outlives_every_edited_file(self):
        asks = [U("please also handle request number %d in the sync client" % i) for i in range(3)]
        edits = [E("/Users/alice/proj/src/sync/module_%d.py" % i) for i in range(3)]
        cut = 0
        for budget in range(250, 451, 10):
            with self.subTest(budget=budget):
                cp = envelope.build(session(edits + asks + [A("Working on it. " * 20)], sid=UUID), self.plain, max_tokens=budget)
                if 0 < len(cp.get("recent_intents", [])) < 3:
                    cut += 1
                    self.assertNotIn("files_touched", cp)
        self.assertTrue(cut)

    def test_budget_below_the_skeleton_raises(self):
        for budget in (50, 120, 195):
            with self.subTest(budget=budget):
                with self.assertRaises(ValueError):
                    self.build(rich(sid=UUID), max_tokens=budget)
        for budget in (30, 90):
            with self.subTest(budget=budget, session=None):
                with self.assertRaises(ValueError):
                    self.build(None, max_tokens=budget)
        self.assertLessEqual(tokens.count_json(self.build(None, max_tokens=110)), 110)
        self.assertLessEqual(tokens.count_json(self.build(rich(sid=UUID), max_tokens=208)), 208)

    def test_the_search_gives_the_stepwise_reference_result(self):
        sessions = [rich(sid=UUID)] + [noisy(seed, events=60 + 50 * seed, width=300 + 700 * seed) for seed in range(4)]
        for n, sess in enumerate(sessions):
            for budget in (FLOOR_UUID, 250, 300, 350, 400, 450, 500):
                with self.subTest(session=n, budget=budget):
                    fast = self.build(sess, max_tokens=budget)
                    with mock.patch("hcp.envelope._fit", envelope._fit_stepwise):
                        slow = self.build(sess, max_tokens=budget)
                    self.assertEqual(json.dumps(fast), json.dumps(slow))

    def test_the_search_agrees_with_the_reference_when_nothing_fits(self):
        for budget in (50, 120, 195):
            with self.subTest(budget=budget):
                with self.assertRaises(envelope.SkeletonTooLarge) as fast:
                    self.build(rich(sid=UUID), max_tokens=budget)
                with mock.patch("hcp.envelope._fit", envelope._fit_stepwise), \
                        self.assertRaises(envelope.SkeletonTooLarge) as slow:
                    self.build(rich(sid=UUID), max_tokens=budget)
                self.assertEqual(str(fast.exception), str(slow.exception))

    def test_fitting_counts_tokens_far_less_than_once_per_step(self):
        calls = []
        real = tokens.count_json
        with mock.patch("hcp.tokens.count_json", lambda o: calls.append(1) or real(o)):
            for seed in range(4):
                calls.clear()
                self.build(noisy(seed, events=200, width=1500), max_tokens=400)
                self.assertLessEqual(len(calls), 40, seed)   # the fit, then the refill of unused budget

    def test_the_final_count_is_exact_when_dropped_tips_a_digit(self):
        # `provenance.dropped` is part of the count, so a fit is only accepted once it has been counted with its true value.
        for start in (0, 9, 99, 998):
            cp = envelope._assemble(rich(sid=UUID), self.plain, 75, 90)
            cp["provenance"]["dropped"] = start
            envelope._fit(cp, 300)
            self.assertLessEqual(tokens.count_json(envelope.compact(cp)), 300, start)
            self.assertGreaterEqual(cp["provenance"]["dropped"], start)

    def test_budget_is_capped_at_the_protocol_ceiling(self):
        cp = self.build(noisy(1), max_tokens=9999)
        self.assertLessEqual(tokens.count_json(cp), schema.MAX_TOKENS)

    def test_dropped_counts_every_cut_and_stays_zero_when_nothing_is_cut(self):
        small = self.build(session([U("fix the bug"), A("done")]))
        self.assertEqual(dropped(small), 0)
        events = [U("ask number %d" % i) for i in range(40)]
        cp = self.build(session(events), max_tokens=500)
        self.assertEqual(len(cp["recent_intents"]) + dropped(cp), 40)
        self.assertEqual(cp["recent_intents"][-1], "ask number 39")

    def test_breadth_before_depth(self):
        asks = ["ask %d " % i + "w" * 250 for i in range(3)]
        cp = self.build(session([U(a) for a in asks]), max_tokens=BREADTH)
        self.assertEqual(len(cp["recent_intents"]), 3)
        self.assertEqual([i[:5] for i in cp["recent_intents"]], ["ask 0", "ask 1", "ask 2"])
        self.assertTrue(all(len(i) < 250 for i in cp["recent_intents"]))
        self.assertLessEqual(tokens.count_json(cp), BREADTH)

    def test_build_is_fast_on_a_400_event_session(self):
        import time
        sess = noisy(9, events=400, width=5400)
        start = time.perf_counter()
        self.build(sess, max_tokens=450)
        self.assertLess(time.perf_counter() - start, 3.0)

    def test_failures_survive_longest_when_trimming_commands(self):
        events = [C("ok-%d" % i, True) for i in range(10)] + [C("bad-a", False, "boom a")] + \
                 [C("ok-late-%d" % i, True) for i in range(10)] + [C("bad-b", False, "boom b")]
        cp = self.build(session(events), max_tokens=500)
        cmds = [c["cmd"] for c in cp["recent_commands_or_errors"]]
        self.assertEqual(cp["open_blockers"], ["bad-b failed: boom b", "bad-a failed: boom a"])
        self.assertNotIn("bad-a", cmds)   # an open failure is listed once, in open_blockers
        self.assertLess(len(cmds), 20)

    def test_oldest_items_go_first(self):
        events = [U("old ask"), E("/x/old.py")] + [U("ask %d" % i) for i in range(20)] + \
                 [E("/x/f%d.py" % i) for i in range(20)] + [E("/x/new.py")]
        for budget in (300, 500):
            with self.subTest(budget=budget):
                cp = self.full(session(events), max_tokens=budget)
                self.assertNotIn("old ask", cp["recent_intents"])
                self.assertNotIn("/x/old.py", cp["files_touched"])
                self.assertEqual(cp["recent_intents"][-1:], ["ask 19"])
                self.assertEqual(cp["files_touched"][-1:], ["/x/new.py"])
        # at the floor nothing but the skeleton is left, and that is still valid
        self.assertEqual(validate.errors(self.build(session(events), max_tokens=FLOOR + 20)), [])

    def test_long_strings_are_cut_in_stages(self):
        events = [U("x" * 3000), A("y" * 3000)]
        loose = self.build(session(events), max_tokens=500)
        tight = self.build(session(events), max_tokens=FLOOR + 20)
        for cp in (loose, tight):
            self.assertLessEqual(len(cp["recent_intents"][0]) if cp.get("recent_intents") else 0, 400)
            self.assertLessEqual(len(cp.get("last_assistant_state", "")), 400)
        loose, tight = envelope.expand(loose), envelope.expand(tight)
        self.assertLess(len(tight["last_assistant_state"]), len(loose["last_assistant_state"]))
        self.assertTrue(loose["last_assistant_state"].endswith("…"))

    def test_paths_are_cut_from_the_left_to_keep_the_filename(self):
        deep = "/" + "/".join(["d" * 20] * 30) + "/final_name.py"
        cp = self.build(session([E(deep)]), max_tokens=500)
        self.assertTrue(cp["files_touched"][0].endswith("final_name.py"))
        self.assertTrue(cp["files_touched"][0].startswith("…"))

    def test_a_cut_never_lands_inside_a_redaction_marker(self):
        marker = "[REDACTED:github_token]"
        text = "a" * 10 + marker + "b" * 10
        for limit in range(5, len(text)):
            for left in (False, True):
                cut = envelope._cut_text(text, limit, left)
                rest = cut.replace(marker, "")
                self.assertNotIn("REDACT", rest, (limit, left, cut))
                self.assertNotIn("[", rest, (limit, left, cut))
                self.assertLessEqual(len(cut), limit)

    def test_built_checkpoints_hold_only_whole_markers(self):
        secret = "ghp_" + "b" * 36
        for pad in range(60, 340, 3):
            for budget in (FLOOR + 40, FLOOR + 120, 500):
                events = [U("w" * pad + " " + secret + " tail words"), A("v" * pad + " " + secret),
                          E("/" + "d" * pad + "/" + secret + "/f.py")]
                cp = self.build(session(events), max_tokens=budget)
                for value in json.dumps(cp).replace("\\u2026", "").split('"'):
                    rest = re.sub(r"\[REDACTED:[a-z_]+\]", "", value)
                    self.assertNotIn("REDACT", rest, (pad, budget, value))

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
        for key in ("model", "captured_at", "recent_intents", "last_assistant_state", "next_action", "open_blockers"):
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
            for budget in (FLOOR_UUID, 300, 450, 500):
                with self.subTest(session=i, budget=budget):
                    cp = self.build(sess, max_tokens=budget)
                    # the one null the schema keeps is a command whose outcome is unknown
                    self.assertFalse(self.contains_null({k: v for k, v in cp.items() if k != "recent_commands_or_errors"}))
                    for item in cp.get("recent_commands_or_errors", []):
                        self.assertFalse(self.contains_null({k: v for k, v in item.items() if k != "ok"}))
                    for key in cp:
                        if key not in schema.REQUIRED:
                            self.assertNotIn(cp[key], ("", [], {}, 0, False), key)

    def planted_free(self):
        return session([U("x"), C("ls", None)], Signals(context_tokens=0, context_window=100), model="")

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
    def planted(self):
        s = SECRETS
        events = [
            U("deploy with key %s now" % s["anthropic"]),
            A("I used %s for the call. Next I'll rotate %s." % (s["github"], s["aws"])),
            C("curl -H 'Authorization: Bearer %s' https://x.example/api" % s["jwt"], False,
              "401 for postgres://app:%s@db.internal/prod" % s["url"]),
            E("/Users/alice/secrets/%s.txt" % s["aws"]),
            X("export FOO_API_KEY=%s failed" % s["assign"]),
        ]
        sig = Signals(rate_limited=True, rate_limit_note="limit for token %s" % s["github"], resets_at="2026-12-21T23:00:00Z",
                      context_tokens=190000, context_window=200000)
        return session(events, sig, sid="sid-%s" % s["aws"], model="model-%s" % s["github"], branch="br-%s" % s["aws"])

    def test_no_planted_secret_survives_in_json_or_markdown(self):
        for budget in (FLOOR, 400, 450, 500):
            with self.subTest(budget=budget):
                cp = self.build(self.planted(), max_tokens=budget)
                blob = json.dumps(cp, ensure_ascii=False) + envelope.render_md(cp)
                for name, secret in SECRETS.items():
                    self.assertNotIn(secret, blob, name)
                self.assertNotIn("/Users/alice", blob)
                self.assertNotIn(self.tmp, blob)

    def test_redactions_applied_counts_the_replacements(self):
        cp = self.build(self.planted(), max_tokens=500)
        self.assertGreaterEqual(cp["redactions_applied"], len(SECRETS))
        self.assertIn("[REDACTED:", json.dumps(cp))

    def test_clean_session_reports_zero(self):
        cp = self.build(session([U("fix the parser"), A("done")]), cwd="")
        self.assertEqual(cp["redactions_applied"], 0)
        self.assertEqual(self.build(session([U("fix")]))["redactions_applied"], 1)   # the working directory path -> ~

    def test_paths_come_out_with_tilde(self):
        cp = self.build(session([E("/Users/alice/proj/a.py"), E(os.path.join(self.tmp, "x", "b.py"))]))
        self.assertEqual(cp["files_touched"], ["~/proj/a.py", "~/x/b.py"])

    def test_the_envelope_scrubs_to_itself(self):
        from hcp.scrub import Scrubber
        cp = self.build(self.planted(), max_tokens=500)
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
        self.assertEqual((cp["recent_intents"], cp["files_touched"], cp["recent_commands_or_errors"], cp["open_blockers"]), ([], [], [], []))
        self.assertEqual(cp["next_action"], "")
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
        cp = envelope.build(session([U("x"), E(elsewhere + "/src/a.py")], cwd=elsewhere), "")
        self.assertEqual(cp["repo_root"], "~/work/app")
        self.assertEqual(cp["head_sha"], "")
        self.assertEqual(cp["files_touched"], ["src/a.py"])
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
    def test_intents_oldest_first_and_assistant_newest(self):
        cp = self.build(session([U("one"), A("first reply"), U("two"), A("second reply"), U("three")]))
        self.assertEqual(cp["recent_intents"], ["one", "two", "three"])
        self.assertEqual(cp["last_assistant_state"], "second reply")

    def test_whitespace_is_folded(self):
        cp = self.build(session([U("a\n\n  b\tc")]))
        self.assertEqual(cp["recent_intents"], ["a b c"])

    def test_files_are_unique_oldest_first_by_last_touch_and_relative_to_the_repo(self):
        root = os.path.join(self.tmp, "r")
        os.makedirs(root)
        git(root, "init", "-q", "-b", "main") if HAVE_GIT else None
        events = [E(root + "/a.py"), E(root + "/sub/b.py"), E(root + "/a.py"), E("/elsewhere/c.py"), E("rel/d.py")]
        cp = self.build(session(events), cwd=root)
        if HAVE_GIT:
            self.assertEqual(cp["files_touched"], ["sub/b.py", "a.py", "/elsewhere/c.py", "rel/d.py"])
        else:
            self.assertEqual(len(cp["files_touched"]), 4)

    @unittest.skipUnless(HAVE_GIT, "git is not installed")
    def test_relative_paths_survive_a_symlinked_checkout(self):
        root = self.repo()
        link = os.path.join(self.tmp, "link")
        os.symlink(root, link)
        cp = self.build(session([E(link + "/x/y.py"), E(root + "/z.py")]), cwd=link)
        self.assertEqual(cp["files_touched"], ["x/y.py", "z.py"])

    @unittest.skipUnless(HAVE_GIT, "git is not installed")
    def test_no_filesystem_call_per_touched_path(self):
        root = self.repo()
        events = [E("/home/nobody/x%d/y.py" % i) for i in range(20)] + [E(root + "/f%d.py" % i) for i in range(20)]
        with mock.patch("os.path.realpath", wraps=os.path.realpath) as real, \
                mock.patch("os.lstat", wraps=os.lstat) as lstat, mock.patch("os.stat", wraps=os.stat) as stat:
            small = self.build(session(events[:2]), cwd=root)
            base = (real.call_count, lstat.call_count, stat.call_count)
            real.reset_mock(), lstat.reset_mock(), stat.reset_mock()
            self.build(session(events), cwd=root)
            self.assertEqual((real.call_count, lstat.call_count, stat.call_count), base)
        self.assertLessEqual(base[0], 8)

    def test_commands_and_errors(self):
        events = [C("ls", True), C("make", False, "no rule"), C("echo", None), C("quiet", False), X("API 500")]
        cp = self.build(session(events))
        self.assertEqual(cp["recent_commands_or_errors"], [{"cmd": "ls", "ok": True}, {"cmd": "echo"}])
        # open failures are listed once, in open_blockers
        self.assertEqual(cp["open_blockers"], ["error: API 500", "quiet failed", "make failed: no rule"])
        resolved = self.build(session([C("make", False, "no rule"), C("make", True)]))
        self.assertEqual(resolved["recent_commands_or_errors"],
                         [{"cmd": "make", "ok": False, "error": "no rule"}, {"cmd": "make", "ok": True}])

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
        self.assertEqual(set(cp["provenance"]), {"truncated", "dropped"})
        stamped = self.build(session([U("x")], last_active="2026-12-21T18:04:11.123456Z"))
        self.assertEqual(stamped["captured_at"], "2026-12-21T18:04:11Z")   # no fractional seconds
        self.assertNotIn("provenance", self.build(session([U("x")], truncated=False)))

    def test_no_wall_clock_in_the_output(self):
        with mock.patch("time.time", side_effect=AssertionError("wall clock read")):
            self.build(rich())


class Blockers(Base):
    def blockers(self, events, signals=None):
        return self.full(session(events, signals))["open_blockers"]

    def test_failed_command_without_a_later_success_is_a_blocker(self):
        self.assertEqual(self.blockers([C("make test", False, "2 failed")]), ["make test failed: 2 failed"])
        self.assertEqual(self.blockers([C("make test", False)]), ["make test failed"])

    def test_a_later_success_clears_it_even_with_different_whitespace(self):
        self.assertEqual(self.blockers([C("make   test", False, "x"), C("make test", True)]), [])

    def test_a_later_failure_after_a_success_reopens_it(self):
        self.assertEqual(self.blockers([C("make", True), C("make", False, "boom")]), ["make failed: boom"])

    def test_unknown_outcome_does_not_clear_a_failure(self):
        self.assertEqual(len(self.blockers([C("make", False, "x"), C("make", None)])), 1)

    def test_one_blocker_per_command_newest_first(self):
        out = self.blockers([C("a", False, "1"), C("b", False, "2"), C("a", False, "3")])
        self.assertEqual(out, ["a failed: 3", "b failed: 2"])

    def test_pressure_is_not_repeated_as_a_blocker(self):
        sig = Signals(rate_limited=True, rate_limit_note="weekly limit", resets_at="2026-12-22T00:00:00Z",
                      context_tokens=950, context_window=1000, quota_used_pct=95.0)
        self.assertEqual(self.blockers([C("x", False, "e")], sig), ["x failed: e"])
        self.assertEqual(self.blockers([], sig), [])

    def test_error_events_are_dead_ends_until_a_later_command_succeeds(self):
        self.assertEqual(self.blockers([X("API 500 on /v1/messages")]), ["error: API 500 on /v1/messages"])
        self.assertEqual(self.blockers([X("API 500"), C("ls", True)]), [])
        self.assertEqual(self.blockers([C("ls", True), X("API 500")]), ["error: API 500"])
        self.assertEqual(self.blockers([X("a"), C("make", False, "boom")]), ["make failed: boom", "error: a"])

    def test_failures_survive_a_tight_budget_longer_than_successes(self):
        events = [C("ok-%d" % i, True) for i in range(12)] + [C("bad", False, "boom")]
        for budget in (FLOOR + 20, 260, 300):
            with self.subTest(budget=budget):
                cp = self.full(session(events), max_tokens=budget)
                self.assertEqual(cp["open_blockers"][:1], ["bad failed: boom"] if cp["open_blockers"] else [])
        cp = self.full(session(events), max_tokens=300)
        cmds = cp["recent_commands_or_errors"]
        self.assertEqual(cp["open_blockers"], ["bad failed: boom"])
        self.assertNotIn("bad", [c["cmd"] for c in cmds])   # listed once, as a blocker
        self.assertLess(len(cmds), 12)   # the oldest successes went first


class NextAction(Base):
    def blockers_of(self, events):
        return self.full(session(events))["open_blockers"]

    def next(self, events, signals=None):
        return self.full(session(events, signals))["next_action"]

    def test_unanswered_ask(self):
        self.assertEqual(self.next([A("done"), U("now do X")]), "Answer: now do X")
        self.assertEqual(self.next([U("first")]), "Answer: first")

    def test_unanswered_ask_beats_a_forward_looking_reply_and_blockers(self):
        events = [A("Next I'll run tests."), C("make", False, "x"), U("stop, do Y")]
        self.assertEqual(self.next(events), "Answer: stop, do Y")

    def test_forward_looking_sentence_from_the_newest_reply(self):
        reply = "I fixed the parser. Next I'll add tests for the empty-input case. All green so far."
        self.assertEqual(self.next([U("fix it"), A(reply)]), "Next I'll add tests for the empty-input case.")

    def test_a_short_forward_sentence_keeps_the_one_before(self):
        reply = "The Checkout test still fails on batching. I'll fix that next."
        self.assertEqual(self.next([U("go"), A(reply)]), reply)

    def test_each_forward_marker(self):
        for marker in ("Then I'll deploy it", "I will rebase it", "TODO: handle retries in it",
                       "Two items remaining in it", "We still need a changelog entry for it", "Next, the docs for it",
                       "I'm going to deploy it", "Let me deploy it", "We need to deploy it"):
            sentence = marker + " after the release branch is cut."
            with self.subTest(sentence=sentence):
                self.assertEqual(self.next([U("go"), A("Done with part one. " + sentence + " Thanks.")]), sentence)

    def test_the_last_forward_sentence_wins(self):
        self.assertEqual(self.next([U("go"), A("Next I'll lint the package. Then I'll push the release branch to origin.")]),
                         "Then I'll push the release branch to origin.")

    def test_a_reply_before_the_newest_ask_is_stale(self):
        events = [U("go"), A("Next I'll lint the whole package tree."), U("ship it"), C("make", False, "boom")]
        self.assertEqual(self.next(events), "Fix: make")
        self.assertEqual(self.next([U("go"), A("Next I'll lint the whole package."), U("ship it"), C("ls", True)]),
                         "Continue: ship it")

    def test_only_the_newest_reply_is_read(self):
        self.assertEqual(self.next([U("go"), A("Next I'll lint."), A("All finished.")]), "Continue: go")

    def test_open_blocker_when_no_forward_sentence(self):
        events = [U("go"), A("Tried it."), C("make", False, "boom")]
        self.assertEqual(self.next(events), "Fix: make")   # the error text is already in open_blockers
        self.assertEqual(self.blockers_of(events), ["make failed: boom"])
        self.assertEqual(self.next([U("go"), A("Tried it."), C("make", False)]), "Fix: make")
        self.assertEqual(self.next([U("go"), A("Tried it."), X("API 500")]), "Fix: API 500")

    def test_the_newest_dead_end_is_fixed_first(self):
        events = [U("go"), A("Tried it."), C("old", False, "e1"), C("new", False, "e2")]
        self.assertEqual(self.next(events), "Fix: new")

    def test_a_rate_limit_is_not_a_next_action(self):
        sig = Signals(rate_limited=True, rate_limit_note="limit", context_tokens=99, context_window=100)
        self.assertEqual(self.next([U("go"), A("Tried it.")], sig), "Continue: go")

    def test_continue_the_newest_ask(self):
        self.assertEqual(self.next([U("old"), A("ok"), U("newest"), A("ok again")]), "Continue: newest")

    def test_empty_when_there_is_nothing(self):
        self.assertEqual(self.next([A("hello")]), "")
        self.assertEqual(self.next([]), "")


class NextStep(Base):
    def next(self, *events):
        return self.build(session(list(events)), "").get("next_action", "")

    def test_a_bare_yes_takes_the_offer_it_answers(self):
        offer = "All tests pass. The only thing left is a line in `CHANGELOG.md`; want me to add it?"
        self.assertEqual(self.next(U("go"), A(offer), U("yes please")),
                         "Do: The only thing left is a line in `CHANGELOG.md`; want me to add it?")
        self.assertEqual(self.next(U("go"), A(offer), U("no, revert it")), "Answer: no, revert it")

    def test_a_list_of_steps_stays_with_the_line_that_opens_it(self):
        self.assertEqual(self.next(U("go"), A("Done.\n\nPlan from here:\n1. Raise the target.\n2. Re-run the load test.")),
                         "Plan from here: Raise the target; Re-run the load test")

    def test_a_next_heading_opens_its_section_and_no_heading_leaks(self):
        self.assertEqual(self.next(U("go"), A("## Done\nBoots.\n\n## Next\nPin the cache format.\n\n## Notes\nNone.")),
                         "Next: Pin the cache format")

    def test_a_cut_step_keeps_its_end(self):
        note = "x" * 170 + ". I'll look at the warning next."
        self.assertEqual(self.next(U("go"), A(note)), note)
        self.assertTrue(envelope._cut_text(note, 90, "middle").endswith("look at the warning next."))

    def test_a_question_to_the_user_is_the_next_step(self):
        self.assertEqual(self.next(U("go"), A("The logins are not on this machine. Could you copy `logins.parquet` over from the bucket?")),
                         "Could you copy `logins.parquet` over from the bucket?")


class LastState(Base):
    def state(self, *events):
        return self.build(session(list(events)), "").get("last_assistant_state", "")

    def test_sentences_carried_by_other_fields_are_not_repeated(self):
        reply = "Lint passes. I suspect a race in the connection pool teardown. I tried a global lock but the test still fails. Next I'll add a barrier around the pool teardown."
        self.assertEqual(self.state(U("go"), A(reply)), "Lint passes.")
        self.assertEqual(self.state(U("go"), A("Next I'll add a barrier around the pool teardown.")), "")

    def test_a_stale_reply_keeps_its_forward_sentence(self):
        self.assertEqual(self.state(U("a"), A("Next I'll add a barrier around the pool teardown."), U("b")), "Next I'll add a barrier around the pool teardown.")


class CoreCuts(Base):
    NOTE = ("dead end: tried memory-mapping the file with the memmap2 crate, but rolled it back because the brief "
            "rules out new dependencies and a BufReader was within 3% anyway.")

    def test_a_dead_end_loses_the_undo_phrase_before_the_approach_or_the_reason(self):
        out = envelope._cut_blocker(self.NOTE, 130)
        self.assertLessEqual(len(out), 130)
        self.assertIn("memmap2 crate…because the brief rules out new dependencies", out)

    def test_every_limit_holds_and_a_second_cut_opens_no_second_gap(self):
        for limit in range(120, 20, -7):
            out = envelope._cut_blocker(self.NOTE, limit)
            self.assertLessEqual(len(out), limit)
            self.assertNotIn("……", out)
            self.assertLessEqual(len(envelope._cut_blocker(out, limit - 5)), limit - 5)
        self.assertEqual(envelope._cut_middle("aaaa bbbb…cccc dddd", 13).count("…"), 1)

    def test_a_failure_loses_directories_before_the_test_name(self):
        line = "pytest tests/payments -q failed: tests/payments/unit/test_client.py::test_timeout_propagates - DID NOT RAISE"
        out = envelope._cut_blocker(line, 100)
        self.assertIn("test_client.py::test_timeout_propagates", out)
        url = "curl failed: https://example.com/a/b/c.json returned 500 " + "x" * 60
        self.assertIn("https://example.com/a/b/c.json", envelope._cut_blocker(url, 100))

    def test_directories_stay_when_two_paths_share_a_name(self):
        line = "madge failed: src/api/v1/index.ts imports src/web/v2/index.ts which imports src/api/v1/index.ts " + "x" * 40
        self.assertIn("src/api/v1/index.ts", envelope._cut_blocker(line, 130))

    def test_a_cut_keeps_the_scope_of_a_failure(self):
        note = ("dead end: tried enabling long paths in the build script for the packager, but it failed only on Windows "
                "because the paths exceed 260 characters in total.")
        self.assertIn("only on Windows", envelope._cut_blocker(note, 140))

    def test_a_success_of_a_chain_resolves_each_part(self):
        events = [U("go"), C("nginx -t", False, "unknown directive"), C("nginx -t && nginx -s reload", True)]
        self.assertNotIn("open_blockers", self.build(session(events), ""))

    def test_failed_is_not_said_twice(self):
        self.assertEqual(envelope._failure_line("npm", "Failed to connect to database"), "npm failed: Failed to connect to database")
        self.assertEqual(envelope._failure_line("x", "ERROR - bad version"), "x failed: bad version")
        self.assertEqual(envelope._failure_line("pytest", "FAILED t.py::a"), "pytest failed: t.py::a")
        self.assertEqual(envelope._failure_line("cargo", "error[E0308]: mismatched"), "cargo failed: error[E0308]: mismatched")


class Markdown(Base):
    def md(self, sess=None, cwd=None, **kw):
        return envelope.render_md(self.build(sess, cwd, **kw))

    @unittest.skipUnless(HAVE_GIT, "git is not installed")
    def test_full_document(self):
        root = self.repo()
        write(root, "a.txt", "one\ntwo\n")
        events = [U("Add retries"), A("Added a decorator. Next I'll run the whole retry test suite."), C("pytest -q", False, "1 failed"), E(root + "/a.txt")]
        sig = Signals(context_tokens=180000, context_window=200000)
        cp = self.build(session(events, sig, model="m-1"), cwd=root)
        md = envelope.render_md(cp)
        lines = md.splitlines()
        self.assertEqual(lines[0], "# Handoff: proj @ main")
        self.assertEqual(lines[2], envelope.NOTICE)
        self.assertIn("claude_code", lines[4])
        self.assertIn("pressure critical", lines[4])
        self.assertIn("context 90.0%", lines[4])
        headings = [ln for ln in lines if ln.startswith("## ")]
        self.assertEqual(headings, ["## Goal", "## Where it stopped", "## Next action",
                                    "## Blockers / dead ends (do not repeat)", "## Files touched", "## Git state"])
        for line in ("- Add retries", "- Added a decorator.", "- Next I'll run the whole retry test suite.", "- pytest -q failed: 1 failed", "- `a.txt`", "- dirty:", "  - ` M a.txt`", "- diff: 1 file changed, 1 insertion(+)"):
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
        template = {"session", "pressure", "tokens", "context", "quota", "resets", "left", "used", "head:", "dirty:", "diff:"}
        for line in envelope.render_md(cp, notice=False).splitlines():
            if line.startswith("#"):
                continue
            for word in line.replace(",", " ").split():
                word = word.strip("`-|").rstrip("%")
                if len(word) > 4 and word not in template:
                    self.assertIn(word, blob.replace(",", ""), word)

    def test_code_spans_survive_backticks(self):
        cp = self.build(session([C("echo `date`", True)]))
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

    def test_unknown_command_outcome_omits_ok_instead_of_null(self):
        cp = self.build(session([U("x"), C("make", None)]))
        self.assertEqual(cp["recent_commands_or_errors"], [{"cmd": "make"}])
        self.assertNotIn("null", json.dumps(cp))
        self.assertEqual(validate.errors(cp), [])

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
