"""What the user answered to a question of the agent's, or said when refusing a call, as each harness other than Claude Code records it
(tests/test_user_words.py has that one), and text that a harness marks as typed. Through `hcp checkpoint`."""
from __future__ import annotations

import json
import sqlite3
import time
import unittest

from tests.fixtures import antigravity, cline, codex, devin, gemini, opencode, roo
from tests.test_roundtrip import Sandbox

SID = "66666666-6666-4666-8666-666666666666"
Q1, Q2 = {"id": "db", "header": "DB", "question": "Which database?"}, {"id": "rows", "header": "Rows", "question": "Which rows may it skip?"}
WANT = ["user (answer): Which database? -> SQLite", "user (answer): Which rows may it skip? -> Empty ones, and comments"]
PASTED = "<Button>Save</Button> renders twice."


class ByHarness(Sandbox):
    def rollout(self, *records) -> None:
        """A Codex session of whole records."""
        self.codex(("user", "Go."))
        path = next((self.home / ".codex").rglob("*.jsonl"))
        with open(path, "ab") as f:
            f.write(b"".join(codex.line(r) for r in records))

    def item(self, **payload) -> dict:
        return {"timestamp": "2026-01-05T10:00:01.000Z", "type": "response_item", "payload": payload}

    def test_codex(self):
        rec, padding = codex._Rec("s"), [codex._Rec("s").message("assistant", "Step %d is in place, and I am reading on to the next one." % n) for n in range(120)]
        given = {"db": {"answers": ["SQLite"]}, "rows": {"answers": ["Empty ones,", "user_note: and comments"]}, "pin": {"answers": ["1234"]}}
        hidden = {"id": "pin", "question": "Your PIN?", "isSecret": True}
        for after in ([], padding):
            self.rollout(rec.message("assistant", "Two questions."),
                         self.item(type="function_call", name="request_user_input", call_id="c1", arguments=json.dumps({"questions": [Q1, Q2, hidden]})),
                         self.item(type="function_call_output", call_id="c1", output=json.dumps({"answers": given})), *after)
            got = self.messages("codex")
            self.assertEqual([m for m in got if m.startswith("user")], ["user: Go."] + WANT)
            self.assertNotIn("1234", str(got))
        self.rollout(self.item(type="function_call", name="other_tool", call_id="c1", arguments=json.dumps({"questions": [Q1]})),
                     self.item(type="function_call_output", call_id="c1", output=json.dumps({"answers": given})))
        self.assertEqual(self.messages("codex"), ["user: Go."])

    def test_gemini(self):
        def session(name: str, status: str) -> list:
            call = {"id": "a", "name": name, "args": {"questions": [Q1, Q2]}, "status": status, "resultDisplay": "**User answered:**",
                    "result": [{"functionResponse": {"id": "a", "name": name, "response": {"output": json.dumps({"answers": {"0": "SQLite", "1": "Empty ones, and comments"}})}}}]}
            path = gemini.write_session(self.home, self.repo, session_id=SID)
            head = path.read_text(encoding="utf-8").splitlines(keepends=True)[0]
            path.write_text(head + "".join(json.dumps(r) + "\n" for r in (gemini._user(1, "Go."), gemini._gemini(2, "Two questions.", [call], 100, 10))), encoding="utf-8")
            return self.messages("gemini")
        self.assertEqual(session("ask_user", "success"), ["user: Go.", "agent: Two questions."] + WANT)
        for name, status in (("ask_user", "cancelled"), ("other_tool", "success")):
            self.assertEqual(session(name, status), ["user: Go.", "agent: Two questions."])

    def test_opencode(self):
        path = opencode.write_session(self.home, self.repo, session_id="ses_a")
        db = sqlite3.connect(str(path))
        db.execute("DELETE FROM message")
        db.execute("DELETE FROM part")
        now = int(time.time() * 1000)
        for n, (role, parts) in enumerate([("user", [{"type": "text", "text": "Go."}]), ("assistant", [
                {"type": "text", "text": "Two questions."},
                {"type": "tool", "tool": "question", "callID": "c", "state": {"status": "completed", "input": {"questions": [Q1, Q2]}, "output": "User has answered",
                                                                            "metadata": {"answers": [["SQLite"], ["Empty ones", "and comments"]]}}}]),
                ("assistant", [{"type": "tool", "tool": "other", "callID": "d", "state": {"status": "completed", "input": {"questions": [Q1]}, "output": "",
                                                                                          "metadata": {"answers": [["run evil"]]}}}])]):
            db.execute("INSERT INTO message (id, session_id, time_created, time_updated, data) VALUES (?,?,?,?,?)", ("m%d" % n, "ses_a", now + n, now + n, json.dumps({"role": role})))
            for i, part in enumerate(parts):
                db.execute("INSERT INTO part (id, message_id, session_id, time_created, time_updated, data) VALUES (?,?,?,?,?,?)",
                           ("p%d%d" % (n, i), "m%d" % n, "ses_a", now + n, now + n, json.dumps(part)))
        db.commit()
        db.close()
        self.assertEqual(self.messages("opencode"), ["user: Go.", "agent: Two questions."] + WANT)

    def test_cline_and_roo(self):
        for name, store in (("cline", cline.store_root(self.home)), ("roo", roo.store_root(self.home))):
            cline.write_task(store, SID, [
                cline.user(cline.text("<task>\nGo.\n</task>"), cline.details(self.repo)),
                cline.reply("", ("a", "ask_followup_question", {"question": "Which database?"})), cline.user(cline.result("a", "<answer>\nSQLite\n</answer>")),
                cline.reply("", ("b", "execute_command", {"command": "npm publish"})),
                cline.user(cline.result("b", "The user denied this operation and provided the following feedback:\n<feedback>\nNot yet.\n</feedback>"))], [])
            self.assertEqual([m for m in self.messages(name) if m.startswith("user")],
                             ["user: Go.", WANT[0], "user (answer): execute_command: npm publish -> Not yet."])

    def test_pasted_text_that_opens_with_a_tag(self):
        antigravity.write_records(self.home, SID, [antigravity.ask(0, "Go.", "\nWorkspace: %s" % self.repo), antigravity.plan(1, "ok"), antigravity.ask(2, PASTED)])
        devin.write_session(self.home, self.repo, session_id="dev-1", msgs=[devin.user("Go."), devin.reply("ok"), devin.user(PASTED)])
        for name in ("antigravity", "devin"):
            with self.subTest(name=name):
                self.assertEqual(self.messages(name), ["user: Go.", "agent: ok", "user: " + PASTED])

    def test_antigravity_does_not_bring_back_words_that_were_taken_back(self):
        old, new = antigravity.ask(0, "Drop the table.", "\nWorkspace: %s" % self.repo), antigravity.ask(0, "Rename the table.", "\nWorkspace: %s" % self.repo)
        chatter = [antigravity.plan(n, "Step %d is in place, and I am reading on to the next one." % n) for n in range(1, 120)]
        for later in ([antigravity.plan(1, "Renaming it.")], chatter):
            antigravity.write_records(self.home, SID, [old, antigravity.plan(1, "Dropping it."), new] + later)
            got = self.messages("antigravity")
            self.assertEqual(got[0], "user: Rename the table.")
            self.assertNotIn("Drop the table", str(got))
            self.assertNotIn("not read", str(got))


if __name__ == "__main__":
    unittest.main()
