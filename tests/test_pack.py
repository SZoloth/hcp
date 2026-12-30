"""`hcp pack`: what counts as evidence of a failure or a reversed edit, how a pack is filled, and the command end to end."""
from __future__ import annotations

import contextlib
import importlib
import importlib.util
import io
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hcp import adapters, handoff, pack, tokens
from hcp.adapters._common import tool_call
from hcp.model import Event, Ref, Session
from tests.fixtures import _story, claude_code, codex, run_cli, sandbox_env, transcript
from tests.fixtures.claude_code import text_block, tool_id
from tests.test_roundtrip import Sandbox

ROOT = Path(__file__).resolve().parents[1]


def shell(command: str, ok, where: str = "/w", **args) -> Event:
    return tool_call("Bash", dict(args, command=command), ok, "" if ok else "Error: boom in %s" % command, ran=True, where=where)


def edit(before: str, after: str, ok: bool = True, path: str = "a.py", **args) -> Event:
    return tool_call("Edit", dict(args, file_path=path, old_string=before, new_string=after), ok)


def names(calls) -> list:
    return [(f.call.command, f.times) for f in pack.failures(calls)[0]]


class Failures(unittest.TestCase):
    def test_a_later_pass_of_the_same_command_clears_a_failure(self):
        self.assertEqual(pack.failures([shell("make", False), shell("make", False), shell("make", True)]), ([], 1))

    def test_a_pass_before_the_failure_clears_nothing(self):
        self.assertEqual(names([shell("make", False), shell("make", True), shell("make", False), shell("make", False)]), [("make", 2)])

    def test_only_the_same_command_in_the_same_place_clears(self):
        for other in (shell("make ", True), shell("make -j2", True), shell("make", True, where="/w/b"), shell("make", True, env="A=1"),
                      shell("make  x", True)):
            self.assertEqual(names([shell("make", False), other]), [("make", 1)])

    def test_a_note_or_a_time_limit_does_not_make_it_another_command(self):
        self.assertEqual(names([shell("make", False, description="Build", timeout=5), shell("make", True, description="Build again")]), [])

    def test_two_commands_with_one_description_are_two(self):
        self.assertEqual(names([shell("make a", False, description="Build"), shell("make b", True, description="Build")]), [("make a", 1)])

    def test_an_unknown_outcome_neither_fails_nor_clears(self):
        for ok, more in ((None, {}), (True, {"run_in_background": True})):
            self.assertEqual(names([shell("make", False), shell("make", ok, **more)]), [("make", 1)])
        self.assertEqual(names([shell("make", None)]), [])

    def test_a_tool_that_is_not_a_shell_is_not_evidence(self):
        self.assertEqual(names([tool_call("Read", {"file_path": "x"}, False, "Error: no such file")]), [])

    def test_passing_and_chain_and_safe_respellings_clear_failures_in_same_place(self):
        self.assertEqual(names([shell("nginx -t", False), shell("nginx -t && nginx -s reload", True)]), [])
        self.assertEqual(names([shell("nginx -t", False, where="/a"), shell("nginx -t && nginx -s reload", True, where="/b")]), [("nginx -t", 1)])
        self.assertEqual(names([shell("mypy --strict scheduler/", False), shell("python -m mypy --strict scheduler", True)]), [])
        self.assertEqual(names([shell("pnpm tsc --noEmit", False), shell("pnpm exec tsc --noEmit -p .", True)]), [])
        self.assertEqual(names([shell('git commit -am "first"', False), shell('git commit -am "second"', True)]), [])
        typo = tool_call("Bash", {"command": "pnmp lint"}, False, "zsh: command not found: pnmp", ran=True, where="/w")
        self.assertEqual(names([typo, shell("pnpm lint", True)]), [])

    def test_cd_env_background_inner_missing_tool_and_non_equivalent_commands_do_not_clear(self):
        # P1 #1: cd/export/subshell/env-switcher in && chain must not credit later components
        self.assertEqual(names([shell("npm test", False), shell("cd frontend && npm test", True)]), [("npm test", 1)])
        self.assertEqual(names([shell("npm ci", False), shell("(cd frontend && npm ci && npm test)", True)]), [("npm ci", 1)])
        self.assertEqual(names([shell("npm test", False), shell("export NODE_ENV=test && npm test", True)]), [("npm test", 1)])
        self.assertEqual(names([shell("npm test", False), shell("nvm use 20 && npm test", True)]), [("npm test", 1)])
        # P1 #2: inner missing binary, uncorrected command-not-found, or distinct known tool must stay listed
        inner = tool_call("Bash", {"command": "npm run build"}, False, "Exit code 127\n> tsc\nsh: tsc: command not found", ran=True, where="/w")
        self.assertEqual(names([inner]), [("npm run build", 1)])
        missing = tool_call("Bash", {"command": "pytest"}, False, "zsh: command not found: pytest", ran=True, where="/w")
        self.assertEqual(names([missing]), [("pytest", 1)])
        missing_pnpm = tool_call("Bash", {"command": "pnpm install"}, False, "zsh: command not found: pnpm", ran=True, where="/w")
        self.assertEqual(names([missing_pnpm, shell("npm install", True)]), [("pnpm install", 1)])
        # P2 #3, #4, #5: env-selecting launchers, rsync trailing slash, backgrounded && chain
        self.assertEqual(names([shell("pytest", False), shell("uv run pytest", True)]), [("pytest", 1)])
        self.assertEqual(names([shell("rsync -a src/ dst", False), shell("rsync -a src dst", True)]), [("rsync -a src/ dst", 1)])
        self.assertEqual(names([shell("make", False), shell("make && ./serve &", True)]), [("make", 1)])


class ReversedEdits(unittest.TestCase):
    def test_an_exact_reverse_counts(self):
        self.assertEqual(pack.reversed_edits([edit("a", "b"), edit("x", "y"), edit("b", "a")]), [("a.py", 1)])

    def test_nothing_less_does(self):
        for calls in ([edit("a", "b")], [edit("a", "b"), edit("b", "c")], [edit("a", "b"), edit("b", "a", path="b.py")],
                      [edit("a", "b"), edit("b", "a", ok=False)], [edit("a", "b", ok=False), edit("b", "a")],
                      [edit("a", "b", replace_all=True), edit("b", "a", replace_all=True)], [edit("a", ""), edit("", "a")],
                      [edit("a", "b"), edit("b", "a "), ]):
            self.assertEqual(pack.reversed_edits(calls), [])

    def test_an_edit_made_again_is_not_reversed(self):
        self.assertEqual(pack.reversed_edits([edit("a", "b"), edit("b", "a"), edit("a", "b")]), [])

    def test_each_part_of_a_multi_edit_counts(self):
        many = tool_call("MultiEdit", {"file_path": "a.py", "edits": [{"old_string": "a", "new_string": "b"}, {"old_string": "c", "new_string": "d"}]}, True)
        self.assertEqual(pack.reversed_edits([many, edit("d", "c"), edit("b", "a")]), [("a.py", 2)])

    def test_the_evidence_holds_no_text_of_the_file(self):
        self.assertNotIn("hunter2", repr(edit("hunter2", "b")))


def talk(*turns, calls=()) -> dict:
    """The arguments of `pack.build` for a session of (kind, text) turns."""
    ref = Ref("claude_code", "11111111-1111-4111-8111-111111111111", "", "/w", 0.0)
    return {"session": Session(ref, events=[Event(k, t) for k, t in turns]), "calls": Session(ref, events=list(calls)), "cwd": "/w"}


class Filling(unittest.TestCase):
    def test_the_agent_is_whole_or_absent_and_every_turn_of_the_user_is_there(self):
        self.assertGreater(self.replies(6), 1)
        self.assertEqual(self.replies(12), 0)   # the turns of the user's need all of the room

    def replies(self, count: int) -> int:
        said = []
        for n in range(count):
            said += [("user", "Ask %d: " % n + "please keep this in mind. " * 12 + "end %d" % n), ("assistant", "Reply %d: " % n + "I did a step. " * (90 if n % 3 else 10) + "stop %d" % n)]
        out = pack.build(**talk(*said))
        self.assertLessEqual(tokens.count_json(out), 2000)
        users = [m for m in out["messages"] if m.startswith("user: ")]
        self.assertEqual([re.search(r"Ask (\d+)", m).group(1) for m in users], [str(n) for n in range(count)])
        self.assertTrue(all(re.search(r"end \d+$", m) for m in users))
        agents = [m[len("agent: "):] for m in out["messages"] if m.startswith("agent: ")]
        self.assertLessEqual(set(agents), {" ".join(t.split()) for k, t in said if k == "assistant"})
        turns = out["evidence"]["turns"]
        self.assertEqual((turns["user"], turns["user_whole"] + turns["user_cut"], turns["agent"], turns["agent_whole"]), (count, count, count, len(agents)))
        return len(agents)

    def test_no_size_passes_its_limit_and_the_newest_ask_stays(self):
        long = [("user" if n % 2 else "assistant", "%d %s last%d" % (n, "wörd 東京 x=1; " * (n * 37 % 400), n)) for n in range(120)]
        calls = [shell("cmd%d --flag %s" % (n, "z" * (n * 7 % 300)), False) for n in range(60)] + [edit("a%d" % n, "b") for n in range(9)]
        calls += [edit("b", "a%d" % n) for n in range(9)]
        for limit in (500, 501, 650, 1000, 1999, 2000):
            out = pack.build(max_tokens=limit, **talk(*long, calls=calls))
            self.assertLessEqual(tokens.count(pack.dumps(out)), limit)
            self.assertLessEqual(tokens.count(pack.render_md(out)), limit)
            self.assertTrue(any(m.endswith("last119") for m in out["messages"]), (limit, out["messages"]))
            self.assertEqual(out["evidence"]["commands_failed"], 60)
            self.assertEqual(out["evidence"]["commands_listed"], len(out.get("failed_commands", [])))
            self.assertIn("failed commands not listed: %d" % (60 - out["evidence"]["commands_listed"]), pack.render_md(out))

    def test_rendered_json_and_markdown_never_exceed_limit_with_many_short_turns(self):
        short = [("user", "turn %d" % n) for n in range(500)]
        out = pack.build(max_tokens=2000, **talk(*short))
        self.assertLessEqual(tokens.count(pack.dumps(out)), 2000)
        self.assertLessEqual(tokens.count(pack.render_md(out)), 2000)

    def test_a_turn_left_out_is_marked_and_the_first_ask_stays(self):
        out = pack.build(**talk(*[("user", "Ask %d " % n + "word " * 60) for n in range(200)]))
        self.assertTrue(out["messages"][0].startswith("user: Ask 0 "))
        self.assertRegex(out["messages"][1], r"^… \d+ user messages left out$")
        self.assertTrue(out["messages"][-1].startswith("user: Ask 199 "))

    def test_a_secret_is_scrubbed_before_any_cut(self):
        key = _story.SECRETS["anthropic"]
        for pad in range(0, 60, 10):
            out = json.dumps(pack.build(**talk(("user", "x" * pad + " word" * 1500 + " " + key + " word" * 1500), ("user", "y " * 4000 + key)),
                                        max_tokens=600))
            self.assertNotIn("sk-ant", out)
            self.assertNotIn("A" * 8, out)
        out = json.dumps(pack.build(**talk(("user", "hi"), calls=[shell("deploy %s --token %s" % ("a" * 140, key), False)])))
        self.assertNotIn("sk-ant", out)

    def test_the_same_session_gives_the_same_pack(self):
        args = talk(("user", "hi"), ("assistant", "ok"), calls=[shell("make", False)])
        self.assertEqual(pack.build(**args), pack.build(**args))


class Stores(unittest.TestCase):
    """The evidence that each adapter takes from its own store."""
    TURNS = [{"user": "go"}, {"cmd": "make a", "ok": False, "output": "Error: a"}, {"cmd": "make b", "ok": False, "output": "Error: b"},
             {"assistant": "Trying again."}, {"cmd": "make a", "ok": True, "output": "fine"}, {"assistant": "done"}]

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = sandbox_env(tmp.name)
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.home = Path(env["HOME"])
        self.repo = self.home / "code" / "app"
        self.repo.mkdir(parents=True)

    def load(self, harness: str, sid: str) -> list:
        ref = next(r for r in adapters.get(harness).discover(str(self.repo)) if r.session_id == sid)
        return adapters.get(harness).load(ref, want=pack.WANT).events

    def test_a_rerun_after_a_message_clears_a_failure_in_every_harness(self):
        for h in transcript.HARNESSES:
            with self.subTest(harness=h):
                sid = "ses_" + "4" * 26 if h == "opencode" else "77777777-7777-4777-8777-777777777777"
                transcript.render(h, self.home, str(self.repo), sid, self.TURNS, 1767607800.0)
                calls = self.load(h, sid)
                self.assertEqual((names(calls), pack.failures(calls)[1]), ([("make b", 1)], 1))

    def test_the_newer_adapters_find_the_failed_command(self):
        for h in ("devin", "antigravity", "cline", "roo", "pi"):
            with self.subTest(harness=h):
                sid = "1767607200000" if h in ("cline", "roo") else "88888888-8888-4888-8888-888888888888"
                importlib.import_module("tests.fixtures." + h).write_session(self.home, str(self.repo), session_id=sid)
                self.assertEqual(names(self.load(h, sid)), [(_story.FAILED_COMMAND, 1)])

    def test_aider_records_no_outcome(self):
        importlib.import_module("tests.fixtures.aider").write_session(self.home, str(self.repo), session_id="x")
        ref = adapters.get("aider").discover(str(self.repo))[0]
        self.assertEqual(pack.failures(adapters.get("aider").load(ref, want=pack.WANT).events), ([], 0))


class ClaudeAndCodex(Sandbox):
    def pack(self, source: str = "claude_code", *args) -> dict:
        return json.loads(self.hcp("pack", source, *args))

    def steps(self, *steps) -> list:
        """Records of Claude Code for (tool, input, result, is_error, extra fields of the result record)."""
        rec = claude_code._Rec(self.repo, "s")
        out = [rec.user("Fix the build")]
        for name, args, result, failed, extra in steps:
            call = rec.tool(name, args, 90_000)
            out += [call, dict(rec.result(tool_id(call), result, failed), **extra)]
        return out

    def test_a_command_that_never_ran_is_not_a_failure(self):
        run = {"command": "make"}
        self.claude(*self.steps(("Bash", run, "PreToolUse:Bash hook error: blocked", True, {}),
                                ("Bash", run, "Exit code 1\nthe user said:\nno", True, {"toolDenialKind": "user-rejected"})))
        self.assertNotIn("failed_commands", self.pack())

    def test_a_pass_that_was_interrupted_clears_nothing(self):
        run = {"command": "make"}
        for told, left in (({"interrupted": True}, 1), ({"backgroundTaskId": "b1"}, 1), ({"interrupted": False}, 0)):
            self.claude(*self.steps(("Bash", run, "Exit code 2\nError: boom", True, {}), ("Bash", run, "fine", False, {"toolUseResult": told})))
            self.assertEqual(self.pack()["evidence"]["commands_failed"], left, told)

    def test_a_call_before_the_text_of_one_record_is_seen(self):
        records = self.steps(("Bash", {"command": "make"}, "Exit code 1\nError: boom", True, {}), ("Bash", {"command": "make"}, "fine", False, {}))
        records[3]["message"]["content"].append(text_block("Running it again."))
        self.claude(*records)
        self.assertEqual(self.pack()["evidence"]["commands_passed_later"], 1)

    def test_edits_put_back_are_listed_by_file(self):
        path = self.repo + "/app.py"
        self.claude(*self.steps(("Edit", {"file_path": path, "old_string": "a = 1", "new_string": "a = 2"}, "updated", False, {}),
                                ("Edit", {"file_path": path, "old_string": "a = 2", "new_string": "a = 1"}, "updated", False, {})))
        out = self.pack()
        self.assertEqual((out["reversed_edits"], out["evidence"]["edits_reversed"]), (["app.py: 1 edit"], 1))

    def codex_calls(self, *items) -> list:
        rec = codex._Rec("s")
        records = [{"timestamp": "2026-01-05T10:00:00.000Z", "type": "session_meta", "payload": {"id": "s", "cwd": self.repo}}, rec.message("user", "go")]
        for n, (name, body, output) in enumerate(items):
            custom = isinstance(body, str)
            records += [(rec.custom if custom else rec.call)(name, body, "c%d" % n), rec.output("c%d" % n, output, custom=custom)]
        path = self.home / "rollout.jsonl"
        path.write_bytes(b"".join(codex.line(r) for r in records))
        return adapters.get("codex").load(Ref("codex", "s", str(path), self.repo, 0.0), want=pack.WANT).events

    def test_codex_needs_an_exit_code(self):
        run = {"command": ["bash", "-lc", "make"], "workdir": self.repo}
        failed = ("shell", run, codex.shell_output(1, "Error: boom"))
        self.assertEqual(names(self.codex_calls(failed, ("shell", run, "aborted by the user"))), [("make", 1)])
        self.assertEqual(names(self.codex_calls(failed, ("shell", run, codex.shell_output(0, "ok")))), [])

    def test_one_exit_code_for_two_commands_blames_neither(self):
        one, two = ('await tools.exec_command({cmd: "a"});', 'await tools.exec_command({cmd: "a"}); await tools.exec_command({cmd: "b"});')
        self.assertEqual(names(self.codex_calls(("exec", one, codex.shell_output(1, "Error: x")))), [("a", 1)])
        self.assertEqual(names(self.codex_calls(("exec", two, codex.shell_output(1, "Error: x")))), [])

    def test_a_codex_patch_and_its_reverse(self):
        patch = "*** Begin Patch\n*** Update File: a.py\n@@ def f():\n x = 1\n-y = 1\n+y = 2\n*** End Patch"
        back = patch.replace("-y = 1\n+y = 2", "-y = 2\n+y = 1")
        ok = codex.shell_output(0, "Success.")
        self.assertEqual(pack.reversed_edits(self.codex_calls(("apply_patch", patch, ok), ("apply_patch", back, ok))), [("a.py", 1)])
        self.assertEqual(pack.reversed_edits(self.codex_calls(("apply_patch", patch, ok), ("apply_patch", back, codex.shell_output(1, "no")))), [])

    def test_the_command_end_to_end(self):
        key = _story.SECRETS["github"]
        self.claude(*self.steps(("Bash", {"command": "make TOKEN=" + key}, "Exit code 1\nError: bad key %s in %s/x" % (key, self.home), True, {})))
        md = self.hcp("pack", "claude_code", "--format", "md")
        self.assertIn("## Failed commands with no later pass\n- bash: make TOKEN=", md)
        self.assertNotIn(key, md)
        self.assertNotIn(str(self.home), md)
        out = Path(self.repo) / "pack.json"
        self.assertRegex(self.hcp("pack", "--out", str(out)), r"^wrote .*pack\.json \(\d+ tokens\)\n$")
        self.assertEqual(json.loads(out.read_text())["schema"], "hcp.pack.v1")
        # a pack that is pasted into the next session is hcp's text, and not something the user said
        before, messages, after = handoff.unwrap(md)
        self.assertEqual((before, messages, after), ("", ["user: Fix the build"], ""))

    def test_a_generic_transcript(self):
        path = Path(self.repo) / "t.jsonl"
        rows = [{"role": "user", "content": "go"}, {"type": "command", "command": "a", "exit_code": 1, "stderr": "Error: x"},
                {"type": "command", "command": "b", "exit_code": 1}, {"type": "command", "command": "a", "exit_code": 0}]
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        self.assertEqual(json.loads(self.hcp("pack", "--transcript", str(path)))["failed_commands"], ["command: b -> failed"])

    def test_wrong_calls(self):
        for args, code in ((["--max-tokens", "499"], 2), (["--max-tokens", "2001"], 2), (["x.json"], 2), (["claude_code", "--transcript", "x"], 2),
                           (["claude_code"], 1), ([], 1)):
            r = run_cli(["pack"] + args, env=self.env, cwd=self.repo)
            self.assertEqual((r.returncode, r.stdout), (code, b""), (args, r.stderr))


class BlindComparison(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with mock.patch.object(sys, "path", list(sys.path)):
            spec = importlib.util.spec_from_file_location("eval_pack", ROOT / "bench" / "eval_pack.py")
            cls.ev = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(cls.ev)

    def test_it_prints_totals_and_nothing_of_a_case(self):
        case = {"id": "CASEID", "harness": "claude_code", "turns": [{"user": "CASETEXT export"}, {"cmd": "make", "ok": False, "output": "Error: CASETEXT boom"},
                {"assistant": "CASETEXT next"}], "expect": {"goal": ["export"], "dead_ends": [["boom"]], "open_blockers": [["CASEMISS"]],
                                                            "next_action": ["next"], "forbid": [["export"]]}}
        broken = {"id": "CASEID2", "harness": "claude_code", "turns": [{"CASETEXT": 1}], "expect": case["expect"]}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cases.json"
            path.write_text(json.dumps({"cases": [case, broken]}))
            for args in ([], ["--json"]):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    self.assertEqual(self.ev.main(["--cases", str(path)] + args), 1)
                self.assertNotIn("CASE", (out.getvalue() + err.getvalue()).replace("cases", ""))
        res = self.ev.compare([case])
        self.assertEqual((res["expected"], res["arms"]["pack"]["found"], res["arms"]["messages"]["found"]), (4, 3, 2))


if __name__ == "__main__":
    unittest.main()
