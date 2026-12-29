import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hcp import tail
from hcp.adapters import _common, generic


def jl(*records) -> bytes:
    return b"".join((json.dumps(r) + "\n").encode("utf-8") for r in records)


class GenericCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        env = {"HOME": self.tmp.name, "CLAUDE_CONFIG_DIR": self.tmp.name, "CODEX_HOME": self.tmp.name,
               "GEMINI_CLI_HOME": self.tmp.name, "OPENCODE_DATA_DIR": self.tmp.name}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def file(self, data: bytes, name="chat-export.jsonl") -> str:
        path = self.dir / name
        path.write_bytes(data)
        return str(path)


class LoadFile(GenericCase):
    def test_not_registered(self):
        from hcp.adapters import ADAPTERS
        self.assertNotIn(generic.NAME, ADAPTERS)

    def test_chat_export(self):
        path = self.file(jl(
            {"role": "system", "content": "You are helpful."},
            {"role": "user", "content": "Fix the build"},
            {"role": "assistant", "content": [{"type": "text", "text": "Running "}, {"type": "text", "text": "make."}]},
            {"role": "tool", "content": "boom"},
            {"type": "command", "command": "make", "exit_code": 2, "stderr": "\n make: *** [all] Error 2\nmore"},
            {"role": "assistant", "content": "Patched it."},
            {"type": "command", "command": "make test", "exit_code": 0},
            {"type": "command", "command": "make lint"},
            {"role": "user", "content": "<system-reminder>ignore</system-reminder>"},
            {"role": "user", "content": [{"type": "text", "text": "thanks   a lot"}]},
        ))
        s = generic.load_file(path, tail.DEFAULT_BUDGET, None)
        self.assertEqual((s.ref.harness, s.ref.session_id, s.ref.path, s.ref.cwd), ("generic", "chat-export", path, ""))
        self.assertAlmostEqual(s.ref.mtime, os.stat(path).st_mtime, places=3)
        self.assertEqual([(e.kind, e.text, e.ok, e.detail) for e in s.events], [
            ("user", "Fix the build", None, ""),
            ("assistant", "Running make.", None, ""),
            ("assistant", "Patched it.", None, ""),
            ("user", "thanks a lot", None, ""),
        ])
        self.assertEqual([(e.tool, e.text, e.ok, e.detail, e.pending) for e in generic.load_file(path, want={"call": 9}).events], [
            ("command", "make", False, "\n make: *** [all] Error 2\nmore", False), ("command", "make test", True, "", False),
            ("command", "make lint", None, "", True)])
        self.assertFalse(s.truncated)
        self.assertIsNone(s.signals.context_tokens)
        self.assertFalse(s.signals.rate_limited)

    def test_counts_per_kind(self):
        path = self.file(jl(*[{"role": "user", "content": "ask %d" % i} for i in range(10)]))
        s = generic.load_file(path, tail.DEFAULT_BUDGET, {"user": 2})
        self.assertEqual([e.text for e in s.events], ["ask 8", "ask 9"])
        self.assertFalse(s.truncated)

    def test_want_empty(self):
        path = self.file(jl({"role": "user", "content": "hi"}) * 3)
        s = generic.load_file(path, tail.DEFAULT_BUDGET, {})
        self.assertEqual(s.events, [])
        self.assertFalse(s.truncated)

    def test_budget_marks_truncated(self):
        rows = [{"role": "tool", "content": "output %d %s" % (i, "x" * 200)} for i in range(2000)] + [{"role": "user", "content": "ask"}]
        path = self.file(jl(*rows))
        s = generic.load_file(path, 100_000, None)
        self.assertTrue(s.truncated)
        self.assertLessEqual(s.bytes_scanned, 100_000 + tail.CHUNK)
        self.assertTrue(s.events)

    def test_malformed_and_invalid_utf8(self):
        path = self.file(b"{broken\n\xff\xfe\n" + jl({"role": "user", "content": "ok"})
                         + b'{"role":"user","content":"caf\xe9"}\n[1,2]\n"str"\n{"role": "user", "cont')
        s = generic.load_file(path, tail.DEFAULT_BUDGET, None)
        self.assertEqual([e.text[:3] for e in s.events], ["ok", "caf"])

    def test_wrong_field_types(self):
        path = self.file(jl(
            {"role": "user", "content": None},
            {"role": "assistant", "content": 5},
            {"role": "user", "content": [1, None, {"type": "image_url", "url": "x"}]},
            {"type": "command", "command": 7},
            {"type": "command", "command": "true", "exit_code": True},
            {"type": "command", "command": "false", "exit_code": "1"},
        ))
        s = generic.load_file(path, tail.DEFAULT_BUDGET, None)
        self.assertEqual([(e.text, e.ok) for e in s.events], [("true", None), ("false", None)])

    def test_missing_and_empty_files(self):
        s = generic.load_file(str(self.dir / "absent.jsonl"), tail.DEFAULT_BUDGET, None)
        self.assertEqual((s.events, s.ref.session_id, s.ref.mtime), ([], "absent", 0.0))
        s = generic.load_file(self.file(b"", "empty.jsonl"), tail.DEFAULT_BUDGET, None)
        self.assertEqual(s.events, [])
        self.assertFalse(s.truncated)

    def test_last_active_from_timestamp(self):
        path = self.file(jl({"role": "user", "content": "a", "timestamp": "2026-01-05T10:00:00Z"},
                            {"role": "user", "content": "b", "timestamp": "2026-01-05T10:05:00Z"}))
        self.assertEqual(generic.load_file(path, tail.DEFAULT_BUDGET, None).last_active, "2026-01-05T10:05:00Z")


class Helpers(unittest.TestCase):
    def test_user_text_filters_harness_noise(self):
        for noisy in ("<command-name>x</command-name>", "Caveat: do not", "This session is being continued from",
                      "[Request interrupted by user]", "# AGENTS.md instructions for /x", "", "  \n "):
            self.assertEqual(_common.user_text(noisy), "")
        self.assertEqual(_common.user_text("  fix   it\nnow "), "fix it now")
        self.assertEqual(_common.user_text("fix it\n<system-reminder>\nnoise\n</system-reminder>"), "fix it")
        self.assertEqual(len(_common.user_text("y" * 1000)), 1000)

    def test_iso_ms(self):
        self.assertEqual(_common.iso_ms(1_767_600_000_000), "2026-01-05T08:00:00Z")
        self.assertEqual(_common.iso_ms(None), "")
        self.assertEqual(_common.iso_ms("x"), "")
        self.assertEqual(_common.iso_ms(1e30), "")

    def test_context_window_override(self):
        for raw, want in (("123456", 123456), ("0", None), ("-5", None), ("abc", None), ("", None)):
            with self.subTest(raw=raw), mock.patch.dict(os.environ, {"HCP_CONTEXT_WINDOW": raw}):
                self.assertEqual(_common.context_window_override(), want)

    def test_rate_limit_pattern(self):
        for text in ("HTTP 429", "RESOURCE_EXHAUSTED", "quota exceeded", "Rate limit", "rate_limit_error", "too many requests"):
            self.assertTrue(_common.RATE_LIMIT.search(text), text)
        for text in ("port 14290 busy", "all good"):
            self.assertFalse(_common.RATE_LIMIT.search(text), text)


if __name__ == "__main__":
    unittest.main()
