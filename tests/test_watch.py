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

from hcp import adapters, core, validate, watch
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

    def test_claude_code_quota_writes_the_handoff_before_the_limit(self):
        home, repo = Path(self.box["home"]), self.box["repo"]
        claude_code.write_session(home, repo, session_id=self.box["ids"]["claude_code"], context_pct=20.0)
        claude_code.write_usage(home, five_hour=60)
        self.assertEqual(watch.tick(repo, 75, 90), ("ok", False))
        claude_code.write_usage(home, five_hour=80)
        self.assertEqual(watch.tick(repo, 75, 90), ("warn", True))
        cp = json.loads((self.out / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual((cp["source_harness"], cp["pressure"]["quota_used_pct"]), ("claude_code", 80.0))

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

    def test_the_newest_session_under_pressure_wins(self):
        os.remove(self.box["paths"]["claude_code"])
        watch.tick(self.box["repo"], 40, 90)
        cp = json.loads((self.out / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(cp["source_harness"], "codex")
        self.assertAlmostEqual(cp["pressure"]["context_pct"], 41.0, delta=1.0)

    def test_the_written_level_follows_the_thresholds_watch_used(self):
        with tempfile.TemporaryDirectory() as d:
            calm = calm_sandbox(d, pct=30.0)
            with mock.patch.dict(os.environ, calm["store"]):
                worst, wrote = watch.tick(calm["repo"], 20, 25)
            self.assertEqual((worst, wrote), ("critical", True))
            cp = json.loads((Path(calm["repo"]) / ".hcp" / "latest.json").read_text(encoding="utf-8"))
            self.assertEqual(cp["pressure"]["level"], "critical")

    def test_an_expired_limit_is_not_written_into_the_handoff(self):
        with tempfile.TemporaryDirectory() as d:
            box = two_sessions(d, (codex, "reset-limited", 95.0, True, 0))
            with mock.patch.dict(os.environ, box["store"]):
                worst, _ = watch.tick(box["repo"], 75, 90, now=codex.RESET_EPOCH + 100)
            self.assertEqual(worst, "critical")
            cp = json.loads((Path(box["repo"]) / ".hcp" / "latest.json").read_text(encoding="utf-8"))
            self.assertEqual(cp["pressure"]["level"], "critical")
            self.assertNotIn("note", cp["pressure"])

    def test_the_loop_says_once_that_a_store_cannot_be_read(self):
        said = []
        ticks = iter(range(100))
        with mock.patch.object(adapters.codex, "discover", side_effect=RuntimeError("boom")):
            watch.run(self.box["repo"], 75, 90, False, 1, 3, said.append, sleep=lambda s: None, clock=lambda: next(ticks))
        self.assertEqual([x.split(" ", 1)[1] for x in said if "cannot read" in x], ["cannot read a store: codex: RuntimeError: boom"])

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


DAY = 86400


def two_sessions(directory: str, *specs) -> dict:
    """A repo (no git) with one session per spec: (writer module, id, context %, rate limited, age in seconds)."""
    root = Path(os.path.realpath(directory))
    repo = root / "home" / "code" / "app"
    repo.mkdir(parents=True)
    now = time.time()
    for writer, sid, pct, limited, age in specs:
        path = writer.write_session(root / "home", str(repo), session_id=sid, context_pct=pct, rate_limited=limited,
                                    mtime=now - age)
        if limited and writer is claude_code:   # these tests are about age, so the limit names no reset time
            Path(path).write_bytes(Path(path).read_bytes().replace(b" \\u00b7 resets 5pm (UTC)", b"").replace(" · resets 5pm (UTC)".encode(), b""))
            os.utime(path, (now - age, now - age))
    return {"repo": str(repo), "env": cli_env(root), "store": sandbox_env(root)}


class LivePressure(unittest.TestCase):
    """Pressure counts only for a live session: a limit that reset, or a session left alone for days, does not."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_an_old_rate_limited_session_does_not_beat_a_live_one(self):
        box = two_sessions(self.tmp.name,
                           (claude_code, "old-limited", 30.0, True, 3 * DAY),
                           (codex, "live-93", 93.0, False, 60))
        with mock.patch.dict(os.environ, box["store"]):
            worst, wrote = watch.tick(box["repo"], 75, 90)
        self.assertEqual((worst, wrote), ("critical", True))
        cp = json.loads((Path(box["repo"]) / ".hcp" / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual((cp["source_harness"], cp["session_id"]), ("codex", "live-93"))

    def test_the_newest_pressured_session_wins_over_a_higher_level(self):
        box = two_sessions(self.tmp.name,
                           (codex, "older-95", 95.0, False, 600),
                           (claude_code, "newer-80", 80.0, False, 30))
        with mock.patch.dict(os.environ, box["store"]):
            watch.tick(box["repo"], 75, 90)
        cp = json.loads((Path(box["repo"]) / ".hcp" / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(cp["session_id"], "newer-80")

    def test_only_stale_pressure_writes_nothing_and_exits_0(self):
        box = two_sessions(self.tmp.name, (claude_code, "idle-limited", 30.0, True, 3 * DAY))
        with mock.patch.dict(os.environ, box["store"]):
            self.assertEqual(watch.tick(box["repo"], 75, 90), ("unknown", False))
        self.assertFalse(os.path.exists(os.path.join(box["repo"], ".hcp")))
        r = run_cli(["watch", "--once"], env=box["env"], cwd=box["repo"])
        self.assertEqual(r.returncode, 0, r.stderr)
        r = run_cli(["watch", "--once", "--active-hours", "100"], env=box["env"], cwd=box["repo"])
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertTrue(os.path.exists(os.path.join(box["repo"], ".hcp", "latest.json")))

    def test_a_rate_limit_that_has_reset_stops_counting(self):
        reset = codex.RESET_EPOCH
        box = two_sessions(self.tmp.name, (codex, "limited-1", 30.0, True, 0))
        with mock.patch.dict(os.environ, box["store"]):
            refs = core.sessions(box["repo"])
            before = core.status_rows(refs, 75, 90, now=reset - 100)[0]
            after = core.status_rows(refs, 75, 90, now=reset + 100)[0]
        self.assertEqual((before["level"], before["rate_limited"]), ("rate_limited", True))
        self.assertIn("limit", before["note"])
        self.assertEqual((after["level"], after["rate_limited"], after["quota_used_pct"], after["note"]),
                         ("ok", False, None, ""))
        self.assertEqual(after["resets_at"], before["resets_at"])

    def test_a_session_idle_over_seven_days_is_not_rate_limited(self):
        box = two_sessions(self.tmp.name, (claude_code, "idle-8d", 30.0, True, 8 * DAY),
                           (claude_code, "idle-6d", 30.0, True, 6 * DAY))
        with mock.patch.dict(os.environ, box["store"]):
            rows = {r["session_id"]: r for r in core.status_rows(core.sessions(box["repo"]), 75, 90, active_hours=24 * 30)}
        self.assertEqual(rows["idle-8d"]["level"], "ok")
        self.assertEqual(rows["idle-6d"]["level"], "rate_limited")
        self.assertFalse(rows["idle-6d"]["stale"])

    def test_staleness_follows_active_hours_and_an_injected_clock(self):
        box = two_sessions(self.tmp.name, (claude_code, "s-1", 95.0, False, 2 * 3600))
        with mock.patch.dict(os.environ, box["store"]):
            refs = core.sessions(box["repo"])
            row = lambda hours, now=None: core.status_rows(refs, 75, 90, active_hours=hours, now=now)[0]  # noqa: E731
            self.assertFalse(row(3)["stale"])
            self.assertTrue(row(1)["stale"])
            self.assertEqual(row(1)["level"], "critical")
            self.assertFalse(core.is_pressure(row(1)))
            self.assertTrue(core.is_pressure(row(3)))
            self.assertEqual(core.worst_level([row(1)]), "unknown")
            self.assertEqual(core.most_pressured([row(1)]), -1)
            self.assertTrue(row(3, now=time.time() + 5 * 3600)["stale"])

    def test_status_marks_stale_sessions_and_does_not_exit_1_for_them(self):
        box = two_sessions(self.tmp.name, (claude_code, "idle-limited", 30.0, True, 3 * DAY),
                           (codex, "live-ok", 30.0, False, 60))
        r = run_cli(["status"], env=box["env"], cwd=box["repo"])
        out = r.stdout.decode()
        self.assertEqual(r.returncode, 0, out)
        self.assertIn("rate_limited (stale)", out)
        rows = {s["session_id"]: s for s in json.loads(run_cli(["status", "--json"], env=box["env"], cwd=box["repo"]).stdout)["sessions"]}
        self.assertEqual((rows["idle-limited"]["level"], rows["idle-limited"]["stale"]), ("rate_limited", True))
        self.assertFalse(rows["live-ok"]["stale"])
        r = run_cli(["status", "--active-hours", "100"], env=box["env"], cwd=box["repo"])
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("(stale)", r.stdout.decode())

    def test_active_hours_must_be_positive(self):
        for bad in ("0", "-3", "nan"):
            for cmd in ("status", "watch"):
                r = run_cli([cmd, "--active-hours", bad], env=cli_env(self.tmp.name), cwd=self.tmp.name)
                self.assertEqual(r.returncode, 2, (cmd, bad, r.stderr))
                self.assertIn("--active-hours", r.stderr.decode())


class Symlinks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.box = seed(self.tmp.name)
        self.outside = Path(self.tmp.name) / "outside"
        self.outside.mkdir()

    def test_a_symlinked_hcp_dir_is_refused_and_nothing_is_written_through_it(self):
        os.symlink(self.outside, Path(self.box["repo"]) / ".hcp")
        r = run_cli(["watch", "--once"], env=cli_env(self.tmp.name), cwd=self.box["repo"])
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertIn("symlink", r.stderr.decode())
        self.assertEqual(os.listdir(self.outside), [])
        self.assertNotIn(b"Traceback", r.stderr)

    def test_a_dangling_symlinked_hcp_dir_is_refused(self):
        os.symlink(self.outside / "nowhere", Path(self.box["repo"]) / ".hcp")
        r = run_cli(["watch", "--once"], env=cli_env(self.tmp.name), cwd=self.box["repo"])
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertFalse((self.outside / "nowhere").exists())

    def test_a_symlinked_output_file_is_refused_and_its_target_is_untouched(self):
        out = Path(self.box["repo"]) / ".hcp"
        out.mkdir()
        victim = self.outside / "victim.txt"
        victim.write_text("keep me")
        os.symlink(victim, out / ".gitignore")
        r = run_cli(["watch", "--once"], env=cli_env(self.tmp.name), cwd=self.box["repo"])
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertEqual(victim.read_text(), "keep me")
        self.assertEqual(sorted(p.name for p in out.iterdir()), [".gitignore"])

    def test_write_handoff_files_raises_unsafe_path(self):
        os.symlink(self.outside, Path(self.box["repo"]) / ".hcp")
        with self.assertRaises(core.UnsafePath):
            watch.write_handoff_files({"schema": "x"}, self.box["repo"])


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
