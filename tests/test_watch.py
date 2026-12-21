"""`hcp watch`: the pressure tick, idempotent file writes, and the polling loop."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from hcp import validate, watch
from tests.fixtures import claude_code, cli_env, codex, run_cli, sandbox_env, seed


def calm_sandbox(directory: str, pct: float = 30.0) -> dict:
    """A repo with one calm Codex session only."""
    root = Path(os.path.realpath(directory))
    (root / "home").mkdir()
    (root / "repo").mkdir()
    codex.write_session(root / "home", str(root / "repo"), session_id="calm-1", context_pct=pct)
    return {"repo": str(root / "repo"), "env": cli_env(root), "store": sandbox_env(root)}


class Tick(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.box = seed(self.tmp.name)
        patcher = mock.patch.dict(os.environ, self.box["env"])
        patcher.start()
        self.addCleanup(patcher.stop)
        self.out = Path(self.box["repo"]) / ".hcp"

    def test_pressure_writes_the_handoff_files(self):
        worst, wrote = watch.tick(self.box["repo"], 75, 90)
        self.assertEqual((worst, wrote), ("rate_limited", True))
        cp = json.loads((self.out / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(validate.errors(cp), [])
        self.assertEqual(cp["source_harness"], "claude_code")
        self.assertTrue((self.out / "HANDOFF.md").read_text(encoding="utf-8").startswith("# Handoff"))
        self.assertEqual((self.out / ".gitignore").read_text(), "*\n")
        self.assertEqual(sorted(p.name for p in self.out.iterdir()), [".gitignore", "HANDOFF.md", "latest.json"])

    def test_tick_is_idempotent(self):
        watch.tick(self.box["repo"], 75, 90)
        before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.out.iterdir()}
        time.sleep(0.02)
        worst, wrote = watch.tick(self.box["repo"], 75, 90)
        self.assertEqual((worst, wrote), ("rate_limited", False))
        after = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.out.iterdir()}
        self.assertEqual(before, after)

    def test_rewrites_when_the_session_changes(self):
        watch.tick(self.box["repo"], 75, 90)
        claude_code.append(Path(self.box["paths"]["claude_code"]),
                           {"type": "user", "sessionId": "x", "cwd": self.box["repo"], "timestamp": "2026-02-01T00:00:00.000Z",
                            "message": {"role": "user", "content": "one more thing: rename the helper"}})
        _, wrote = watch.tick(self.box["repo"], 75, 90)
        self.assertTrue(wrote)
        self.assertIn("rename the helper", (self.out / "latest.json").read_text(encoding="utf-8"))

    def test_the_most_pressured_session_wins(self):
        os.remove(self.box["paths"]["claude_code"])
        watch.tick(self.box["repo"], 40, 90)
        cp = json.loads((self.out / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(cp["source_harness"], "opencode")
        self.assertAlmostEqual(cp["pressure"]["context_pct"], 45.0, delta=1.0)

    def test_calm_sessions_write_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            calm = calm_sandbox(d)
            with mock.patch.dict(os.environ, calm["store"]):
                self.assertEqual(watch.tick(calm["repo"], 75, 90), ("ok", False))
            self.assertFalse(os.path.exists(os.path.join(calm["repo"], ".hcp")))

    def test_no_sessions_is_unknown_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(watch.tick(d, 75, 90), ("unknown", False))
            self.assertEqual(os.listdir(d), [])


class Run(unittest.TestCase):
    def test_loop_prints_changes_and_stops_at_the_deadline(self):
        now = [0.0]
        lines, slept = [], []
        with mock.patch.object(watch, "tick", side_effect=[("ok", False), ("ok", False), ("warn", True), ("warn", False),
                                                           ("warn", False)]):
            code = watch.run("/x", 75, 90, once=False, interval=1.0, duration=4.0, emit=lines.append,
                             sleep=lambda s: (slept.append(s), now.__setitem__(0, now[0] + s)),
                             clock=lambda: now[0])
        self.assertEqual(code, 0)
        self.assertEqual(len(lines), 2)
        self.assertIn("ok", lines[0])
        self.assertIn("warn (handoff written", lines[1])
        self.assertEqual(sum(slept), 4.0)

    def test_ctrl_c_exits_0(self):
        with mock.patch.object(watch, "tick", side_effect=KeyboardInterrupt):
            self.assertEqual(watch.run("/x", 75, 90, False, 1.0, None, emit=lambda s: None), 0)

    def test_once_exit_codes(self):
        lines = []
        with mock.patch.object(watch, "tick", return_value=("critical", True)):
            self.assertEqual(watch.run("/x", 75, 90, True, 5, None, lines.append), 1)
        with mock.patch.object(watch, "tick", return_value=("critical", False)):
            self.assertEqual(watch.run("/x", 75, 90, True, 5, None, lines.append), 1)
        with mock.patch.object(watch, "tick", return_value=("ok", False)):
            self.assertEqual(watch.run("/x", 75, 90, True, 5, None, lines.append), 0)
        self.assertEqual(lines[-1], "ok")


class Cli(unittest.TestCase):
    def test_once_with_pressure_exits_1_and_writes_files(self):
        with tempfile.TemporaryDirectory() as d:
            box = seed(d)
            env = cli_env(d)
            r = run_cli(["watch", "--once", "--warn-pct", "75"], env=env, cwd=box["repo"])
            self.assertEqual(r.returncode, 1, r.stderr)
            self.assertIn("rate_limited", r.stdout.decode())
            out = Path(box["repo"]) / ".hcp"
            self.assertEqual(validate.errors(json.loads((out / "latest.json").read_text(encoding="utf-8"))), [])
            self.assertTrue((out / "HANDOFF.md").read_text(encoding="utf-8").startswith("# Handoff"))
            r = run_cli(["watch", "--once"], env=env, cwd=box["repo"])
            self.assertEqual(r.returncode, 1)
            self.assertNotIn("written", r.stdout.decode())

    def test_once_without_pressure_exits_0_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            calm = calm_sandbox(d)
            r = run_cli(["watch", "--once"], env=calm["env"], cwd=calm["repo"])
            self.assertEqual((r.returncode, r.stdout.decode()), (0, "ok\n"))
            self.assertFalse(os.path.exists(os.path.join(calm["repo"], ".hcp")))
            r = run_cli(["watch", "--once", "--warn-pct", "20"], env=calm["env"], cwd=calm["repo"])
            self.assertEqual(r.returncode, 1)

    def test_loop_for_a_second_exits_0_with_output(self):
        with tempfile.TemporaryDirectory() as d:
            box = seed(d)
            r = run_cli(["watch", "--interval", "0.2", "--for", "1"], env=cli_env(d), cwd=box["repo"], timeout=15)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("rate_limited", r.stdout.decode())

    def test_ctrl_c_in_loop_mode_exits_0(self):
        with tempfile.TemporaryDirectory() as d:
            box = seed(d)
            p = subprocess.Popen([sys.executable, "-m", "hcp", "watch", "--interval", "0.2"], env=cli_env(d),
                                 cwd=box["repo"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                first = p.stdout.readline()
                self.assertIn(b"rate_limited", first)
                p.send_signal(signal.SIGINT)
                code = p.wait(timeout=10)
                err = p.stderr.read()
                self.assertEqual(code, 0, err)
                self.assertNotIn(b"Traceback", err)
            finally:
                if p.poll() is None:
                    p.kill()
                    p.wait()
                p.stdout.close()
                p.stderr.close()


if __name__ == "__main__":
    unittest.main()
