"""Experimental local replay through the CLI and seeded adapter stores."""
import importlib
import json
import tempfile
import unittest

from hcp import adapters, tokens
from tests.fixtures import claude_code, cli_env, codex, run_cli, seed
from tests.test_roundtrip import Sandbox


class Replay(Sandbox):
    def test_range_failure_file_and_stale_window(self):
        rec = claude_code._Rec(self.repo, "r")
        call = rec.tool("Bash", {"command": "check src/app.py"})
        secret = "sk-ant-api03-" + "A123456789abcdefgh" * 5
        records = (
            rec.user("Fix src/app.py."),
            call,
            rec.result(claude_code.tool_id(call), "First line\nfailed: " + secret, True),
            rec.assistant([claude_code.text_block("Fixed src/app.py.backup first.")], 1000),
        )
        self.claude(*records)
        manifest = json.loads(self.hcp("manifest", "claude_code"))
        self.assertEqual(manifest["goal"], "Fix src/app.py.")
        self.assertLessEqual(tokens.count_json(manifest), 500)
        snapshot = manifest["snapshot"]
        pull = ("events", manifest["session_id"], "--snapshot", snapshot)

        failure = self.hcp(*pull, "--failures", "--details")
        self.assertNotIn(secret, failure)
        event, = json.loads(failure)["events"]
        self.assertFalse(event["ok"])
        self.assertIn("First line\nfailed:", event["detail"])
        self.assertIn("[REDACTED", event["detail"])
        self.assertEqual(json.loads(self.hcp(*pull, "--range", "2..2", "--details"))["events"], [event])

        preview = json.loads(self.hcp(*pull, "--failures"))["events"][0]
        self.assertEqual(preview["detail"], "")
        self.assertTrue(preview["detail_available"])
        hits = json.loads(self.hcp(*pull, "--file", "src/app.py"))["events"]
        self.assertEqual([r["position"] for r in hits], [1, 2])
        self.assertEqual(run_cli((*pull, "--range", "2..50"), self.env, self.repo).returncode, 2)

        self.claude(*records, rec.user("Keep the original API."))
        stale = run_cli(pull, self.env, self.repo)
        self.assertEqual(stale.returncode, 1)
        self.assertEqual(stale.stdout, b"")

    def test_question_answer_is_never_duplicated_as_raw_tool_output(self):
        from tests.test_user_words import Answers

        self.rec = claude_code._Rec(self.repo, "question")
        secret = "q7Zt0pXw9LmN4rVb"
        records = Answers.ask(self, ("What is the API token?", secret))
        self.claude(self.rec.user("Fix the import."), *records)
        raw = self.hcp("events", "claude_code", "--details")
        self.assertFalse(secret in raw, "private interactive reply escaped via tool output")
        self.assertIn("[REDACTED:secret]", raw)

    def test_codex_hides_raw_result_even_for_secret_only_question(self):
        self.codex(("user", "Fix the import."))
        path = next((self.home / ".codex").rglob("*.jsonl"))
        pin = "4711"
        args = {"questions": [{"id": "pin", "question": "What is the PIN?", "isSecret": True}]}
        result = {"answers": {"pin": {"answers": [pin]}}}
        records = [
            {"type": "function_call", "name": "request_user_input", "call_id": "c1", "arguments": json.dumps(args)},
            {"type": "function_call_output", "call_id": "c1", "output": json.dumps(result)},
        ]
        with path.open("ab") as stream:
            for record in records:
                stream.write(codex.line({"type": "response_item", "payload": record}))
        raw = self.hcp("events", "codex", "--details")
        rows = json.loads(raw)["events"]
        self.assertFalse(any(pin in row["detail"] or pin in row["text"] for row in rows),
                         "secret-only result escaped via the tool output")
        self.assertEqual(rows[-1]["tool"], "request_user_input")

    def test_oversized_detail_is_retrievable_in_budgeted_fragments(self):
        rec = claude_code._Rec(self.repo, "large")
        call = rec.tool("Bash", {"command": "check app.py"})
        detail = "Check the retry order. " * 550 + "Final marker."
        self.claude(rec.user("Fix the retry."), call, rec.result(claude_code.tool_id(call), detail, True))
        raw = self.hcp("events", "claude_code", "--details")
        self.assertLessEqual(tokens.count(raw), 2000)
        page = json.loads(raw)
        event = page["events"][-1]
        self.assertIn("detail", event["fragment_fields"])
        pull = ("events", "claude_code", "--snapshot", page["snapshot"], "--fragment", str(event["position"]), "--field", "detail")
        rebuilt, offset = [], 0
        while offset is not None:
            raw = self.hcp(*pull, "--offset", str(offset))
            self.assertLessEqual(tokens.count(raw), 2000)
            fragment = json.loads(raw)
            rebuilt.append(fragment["text"])
            offset = fragment["next_offset"]
        self.assertEqual("".join(rebuilt), detail)

    def test_pagination_and_window_boundary_are_explicit(self):
        self.codex(("user", "First ask"), *(("assistant", "Reply %d." % i) for i in range(280)))
        manifest = json.loads(self.hcp("manifest", "codex"))
        self.assertTrue(manifest["incomplete"])
        self.assertEqual(manifest["goal"], "First ask")
        first = json.loads(self.hcp("events", "codex"))
        older = json.loads(self.hcp("events", "codex", "--before", str(first["next_before"])))
        self.assertEqual(first["snapshot"], older["snapshot"])
        self.assertEqual(older["events"][-1]["position"] + 1, first["events"][0]["position"])


    def test_manifest_pushes_user_vetoes_corrections_and_assistant_state_in_turn_one(self):
        rec = claude_code._Rec(self.repo, "conformance")
        secret = "sk-ant-api03-" + "Z987654321abcdefgh" * 5
        call = rec.tool("Bash", {"command": "pytest tests/test_billing.py"})
        records = (
            rec.user("Fix billing retries in src/billing.py."),
            rec.assistant([claude_code.text_block("Tried adding a local cache, hit stale totals.")], 900),
            call,
            rec.result(claude_code.tool_id(call), "AssertionError: duplicate charge with " + secret, True),
            rec.user("Never add a Redis dependency and do not rewrite the SQL schema."),
            rec.assistant([claude_code.text_block("Open blocker: lock timeout in worker.py. Next: switch to idempotency keys.")], 1100),
            rec.user("Correction: keep the retry window at 30 seconds, not 60."),
        )
        self.claude(*records)
        raw = self.hcp("manifest", "claude_code")
        self.assertLessEqual(tokens.count(raw), 500)
        self.assertNotIn(secret, raw)
        manifest = json.loads(raw)
        self.assertEqual(manifest["goal"], "Fix billing retries in src/billing.py.")
        self.assertEqual(manifest["latest_user"]["text"], "Correction: keep the retry window at 30 seconds, not 60.")
        self.assertIn("Never add a Redis dependency", " ".join(t["text"] for t in manifest["user_turns"]))
        self.assertIn("idempotency keys", manifest["latest_assistant"]["text"])
        self.assertIn("pytest tests/test_billing.py", manifest["latest_failure"]["text"])

        pulled = self.hcp("events", manifest["session_id"], "--snapshot", manifest["snapshot"], "--failures", "--details")
        self.assertLessEqual(tokens.count(pulled), 2000)
        self.assertNotIn(secret, pulled)
        self.assertIn("duplicate charge", pulled)
        self.assertIn("[REDACTED", pulled)


class ReplayAdapters(unittest.TestCase):
    def test_every_reader_replays_its_seeded_session(self):
        with tempfile.TemporaryDirectory() as directory:
            box = seed(directory, cursor=True)
            for name in adapters.ADAPTERS:
                with self.subTest(harness=name):
                    if name not in box["ids"]:
                        writer = importlib.import_module("tests.fixtures." + name)
                        writer.write_session(box["home"], box["repo"], session_id="66666666-6666-4666-8666-666666666666")
                    env = cli_env(directory)
                    manifest = run_cli(("manifest", name), env, box["repo"])
                    self.assertEqual(manifest.returncode, 0, manifest.stderr)
                    data = json.loads(manifest.stdout)
                    self.assertTrue(data["positions"])
                    page = run_cli(("events", name, "--snapshot", data["snapshot"]), env, box["repo"])
                    self.assertEqual(page.returncode, 0, page.stderr)
                    self.assertTrue(json.loads(page.stdout)["events"])
