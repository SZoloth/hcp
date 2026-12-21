import copy
import json
import unittest

from hcp import schema, tokens, validate
from hcp.model import Event, Ref, Session, Signals

VALID = {
    "schema": "hcp.checkpoint.v1", "source_harness": "claude_code", "session_id": "s-1",
    "model": "m", "captured_at": "2026-12-21T18:04:11Z", "repo_root": "~/p", "branch": "main",
    "head_sha": "c638ecda", "dirty_files": [" M a.py"], "diff_stat": "1 file changed",
    "pressure": {"level": "warn", "context_pct": 80.5, "quota_used_pct": 12, "note": "slow down",
                 "resets_at": "2026-12-22T00:00:00Z"},
    "recent_intents": ["fix it"], "last_assistant_state": "done", "files_touched": ["a.py"],
    "recent_commands_or_errors": [{"cmd": "ls", "ok": True}, {"cmd": "make", "ok": False, "error": "boom"}, {"cmd": "x"}],
    "open_blockers": ["make failed: boom"], "next_action": "Continue: fix it", "redactions_applied": 0,
    "provenance": {"truncated": True, "dropped": 2},
}


def mutated(path, value):
    obj = copy.deepcopy(VALID)
    target = obj
    for key in path[:-1]:
        target = target[key]
    if value is KeyError:
        del target[path[-1]]
    else:
        target[path[-1]] = value
    return obj


class Errors(unittest.TestCase):
    def test_valid_envelope_has_no_errors(self):
        self.assertEqual(validate.errors(VALID), [])

    def test_the_smallest_compact_envelope_is_valid(self):
        minimal = {"schema": "hcp.checkpoint.v1", "source_harness": "generic", "session_id": "", "repo_root": "",
                   "branch": "", "head_sha": "", "pressure": {"level": "unknown"}, "redactions_applied": 0}
        self.assertEqual(validate.errors(minimal), [])
        self.assertEqual(sorted(minimal), sorted(schema.REQUIRED))

    def test_a_null_is_never_a_valid_value(self):
        for key in ("model", "captured_at", "diff_stat", "last_assistant_state", "next_action", "dirty_files", "provenance"):
            with self.subTest(key=key):
                errs = validate.errors(mutated([key], None))
                self.assertTrue(errs and all(e.startswith("/" + key) for e in errs), errs)

    def test_each_keyword_is_enforced_with_a_path(self):
        cases = [
            (["schema"], "hcp.checkpoint.v2", "/schema"),                       # const
            (["hcp"], "9", "/hcp"),                                             # removed field is now unexpected
            (["pressure", "level"], "panic", "/pressure/level"),                # enum
            (["provenance", "extractor"], "llm", "/provenance/extractor"),      # removed field is now unexpected
            (["source_harness"], "Claude Code", "/source_harness"),             # pattern
            (["head_sha"], "XYZ", "/head_sha"),                                 # pattern
            (["head_sha"], "abc", "/head_sha"),                                 # pattern (too short)
            (["head_sha"], None, "/head_sha"),                                  # null is no longer a value
            (["next_action"], "x" * 401, "/next_action"),                       # maxLength
            (["recent_intents", 0], "x" * 401, "/recent_intents/0"),            # maxLength via items
            (["redactions_applied"], -1, "/redactions_applied"),                # minimum
            (["provenance", "dropped"], -3, "/provenance/dropped"),             # minimum
            (["redactions_applied"], 1.5, "/redactions_applied"),               # integer
            (["redactions_applied"], True, "/redactions_applied"),              # bool is not an integer
            (["pressure", "rate_limited"], False, "/pressure/rate_limited"),    # removed field is now unexpected
            (["pressure", "context_pct"], "80", "/pressure/context_pct"),       # number
            (["pressure", "context_pct"], None, "/pressure/context_pct"),       # null is no longer a value
            (["pressure", "resets_at"], None, "/pressure/resets_at"),           # null is no longer a value
            (["pressure", "headroom_tokens"], 1.5, "/pressure/headroom_tokens"),
            (["dirty_files"], "not a list", "/dirty_files"),                    # array
            (["dirty_files", 0], 5, "/dirty_files/0"),                          # items type
            (["recent_commands_or_errors", 0, "cmd"], 7, "/recent_commands_or_errors/0/cmd"),
            (["recent_commands_or_errors", 1, "ok"], "yes", "/recent_commands_or_errors/1/ok"),
            (["pressure"], [], "/pressure"),                                    # object
        ]
        for path, value, where in cases:
            with self.subTest(path=path, value=str(value)[:20]):
                errs = validate.errors(mutated(path, value))
                self.assertTrue(errs, "no error reported")
                self.assertTrue(all(e.startswith(where) for e in errs), errs)

    def test_missing_required_fields(self):
        for key in schema.SCHEMA["required"]:
            with self.subTest(key=key):
                self.assertEqual(validate.errors(mutated([key], KeyError)), ["/%s: required" % key])
        self.assertEqual(validate.errors(mutated(["pressure", "level"], KeyError)), ["/pressure/level: required"])
        self.assertEqual(validate.errors(mutated(["recent_commands_or_errors", 0, "cmd"], KeyError)),
                         ["/recent_commands_or_errors/0/cmd: required"])
        self.assertEqual(validate.errors(mutated(["recent_commands_or_errors", 0, "ok"], KeyError)), [])

    def test_additional_properties_are_rejected(self):
        for path in (["extra"], ["hcp"], ["pressure", "extra"], ["pressure", "headroom_tokens"], ["pressure", "rate_limited"],
                     ["provenance", "extractor"], ["provenance", "bytes_scanned"], ["provenance", "extra"], ["recent_commands_or_errors", 0, "extra"]):
            with self.subTest(path=path):
                errs = validate.errors(mutated(path, 1))
                self.assertEqual(errs, ["/%s: unexpected field" % "/".join(map(str, path))])

    def test_optional_error_field_is_allowed(self):
        self.assertEqual(validate.errors(mutated(["recent_commands_or_errors", 0, "error"], "boom")), [])

    def test_allowed_alternatives(self):
        for path, value in ((["pressure", "context_pct"], 0), (["pressure", "context_pct"], 5),
                            (["pressure", "resets_at"], "2026-12-22T00:00:00Z"), (["head_sha"], ""),
                            (["head_sha"], "c638ecd" + "0" * 33), (["next_action"], "x" * 400)):
            with self.subTest(path=path, value=str(value)[:12]):
                self.assertEqual(validate.errors(mutated(path, value)), [])

    def test_non_objects_at_the_root(self):
        for value in ([], "x", 3, None):
            with self.subTest(value=value):
                errs = validate.errors(value)
                self.assertEqual(len(errs), 1)
                self.assertTrue(errs[0].startswith("(root): expected object"))

    def test_every_error_is_reported_not_just_the_first(self):
        obj = mutated(["schema"], "bad")
        obj["extra"] = 1
        del obj["branch"]
        self.assertEqual(len(validate.errors(obj)), 3)

    def test_agrees_with_a_built_envelope(self):
        from hcp import envelope
        sess = Session(Ref("codex", "s", "/p", "", 0.0), Signals(context_tokens=10, context_window=100),
                       [Event("user", "hi")], "m", "", "2026-12-21T00:00:00Z")
        self.assertEqual(validate.errors(envelope.build(sess, "")), [])


class Breakdown(unittest.TestCase):
    def test_one_row_per_top_level_key_in_schema_order(self):
        rows = validate.breakdown(VALID)
        self.assertEqual([k for k, _ in rows], list(VALID))
        self.assertEqual([k for k, _ in rows], [k for k in schema.SCHEMA["properties"] if k in VALID])

    def test_counts_include_the_key(self):
        rows = dict(validate.breakdown(VALID))
        for key, value in VALID.items():
            self.assertEqual(rows[key], tokens.count('"%s":' % key) + tokens.count_json(value))

    def test_rows_add_up_to_about_the_total(self):
        total = tokens.count_json(VALID)
        summed = sum(n for _, n in validate.breakdown(VALID))
        self.assertLessEqual(abs(total - summed), 0.2 * total)   # each row is rounded up on its own

    def test_follows_schema_order_regardless_of_dict_order_and_keeps_unknown_keys_last(self):
        shuffled = dict(reversed(list(VALID.items())))
        shuffled["zzz"] = 1
        shuffled["aaa"] = 2
        keys = [k for k, _ in validate.breakdown(shuffled)]
        self.assertEqual(keys, [k for k in schema.SCHEMA["properties"] if k in VALID] + ["aaa", "zzz"])

    def test_empty_object(self):
        self.assertEqual(validate.breakdown({}), [])

    def test_is_json_serializable(self):
        json.dumps(validate.breakdown(VALID))


if __name__ == "__main__":
    unittest.main()
