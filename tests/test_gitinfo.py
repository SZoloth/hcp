import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from hcp import gitinfo

HAVE_GIT = shutil.which("git") is not None
IDENT = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]


def git(cwd, *args):
    subprocess.run(["git"] + IDENT + list(args), cwd=cwd, check=True, capture_output=True)


def write(root, name, text="x\n"):
    path = os.path.join(root, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = os.path.realpath(tmp.name)
        env = mock.patch.dict(os.environ, {"HOME": self.tmp, "CLAUDE_CONFIG_DIR": self.tmp, "CODEX_HOME": self.tmp,
                                           "GEMINI_CLI_HOME": self.tmp, "OPENCODE_DATA_DIR": self.tmp})
        env.start()
        self.addCleanup(env.stop)


@unittest.skipUnless(HAVE_GIT, "git is not installed")
class Snapshot(Base):
    def repo(self, name="proj", branch="main"):
        root = os.path.join(self.tmp, name)
        os.makedirs(root)
        git(root, "init", "-q", "-b", branch)
        return root

    def test_clean_repo(self):
        root = self.repo()
        write(root, "a.txt")
        git(root, "add", "a.txt")
        git(root, "commit", "-q", "-m", "chore: init")
        snap = gitinfo.snapshot(root)
        self.assertEqual(snap["repo_root"], root)
        self.assertEqual(snap["branch"], "main")
        self.assertRegex(snap["head_sha"], r"^[0-9a-f]{12}$")
        self.assertEqual(snap["dirty_files"], [])
        self.assertEqual(snap["diff_stat"], "")

    def test_dirty_repo_reports_status_lines_and_diff_stat(self):
        root = self.repo()
        write(root, "a.txt", "one\n")
        write(root, "b.txt")
        git(root, "add", ".")
        git(root, "commit", "-q", "-m", "chore: init")
        write(root, "a.txt", "one\ntwo\nthree\n")
        write(root, "newdir/c.txt")
        git(root, "rm", "-q", "--cached", "b.txt")
        snap = gitinfo.snapshot(root)
        self.assertIn(" M a.txt", snap["dirty_files"])
        self.assertIn("?? newdir/", snap["dirty_files"])
        self.assertIn("D  b.txt", snap["dirty_files"])
        self.assertRegex(snap["diff_stat"], r"^2 files? changed")

    def test_subdirectory_resolves_to_the_repo_root(self):
        root = self.repo()
        write(root, "sub/deep/a.txt")
        git(root, "add", ".")
        git(root, "commit", "-q", "-m", "chore: init")
        self.assertEqual(gitinfo.snapshot(os.path.join(root, "sub", "deep"))["repo_root"], root)

    def test_dirty_files_are_capped_at_twenty(self):
        root = self.repo()
        for i in range(30):
            write(root, "f%02d.txt" % i)
        snap = gitinfo.snapshot(root)
        self.assertEqual(len(snap["dirty_files"]), 20)
        self.assertEqual(snap["dirty_files"][0], "?? f00.txt")

    def test_unicode_paths_are_not_quoted(self):
        root = self.repo()
        write(root, "café.txt")
        self.assertIn("?? café.txt", gitinfo.snapshot(root)["dirty_files"])

    def test_branch_names(self):
        root = self.repo(branch="feature/x-1")
        write(root, "a.txt")
        git(root, "add", ".")
        git(root, "commit", "-q", "-m", "chore: init")
        self.assertEqual(gitinfo.snapshot(root)["branch"], "feature/x-1")
        git(root, "checkout", "-q", "--detach")
        snap = gitinfo.snapshot(root)
        self.assertEqual(snap["branch"], "")
        self.assertRegex(snap["head_sha"], r"^[0-9a-f]{12}$")

    def test_tracking_branch_suffix_is_dropped(self):
        remote = self.repo("remote")
        write(remote, "a.txt")
        git(remote, "add", ".")
        git(remote, "commit", "-q", "-m", "chore: init")
        clone = os.path.join(self.tmp, "clone")
        git(self.tmp, "clone", "-q", remote, clone)
        self.assertEqual(gitinfo.snapshot(clone)["branch"], "main")

    def test_repo_without_commits_has_branch_but_no_sha(self):
        root = self.repo(branch="trunk")
        write(root, "a.txt")
        snap = gitinfo.snapshot(root)
        self.assertEqual(snap["repo_root"], root)
        self.assertEqual(snap["branch"], "trunk")
        self.assertEqual(snap["head_sha"], "")
        self.assertEqual(snap["diff_stat"], "")
        self.assertEqual(snap["dirty_files"], ["?? a.txt"])

    def test_read_only_and_lock_free(self):
        root = self.repo()
        write(root, "a.txt")
        calls = []
        real = subprocess.run

        def spy(*a, **k):
            calls.append((a[0], k))
            return real(*a, **k)

        with mock.patch("hcp.gitinfo.subprocess.run", spy):
            gitinfo.snapshot(root)
        self.assertLessEqual(len(calls), 3)
        for argv, kw in calls:
            self.assertEqual(kw["env"]["GIT_OPTIONAL_LOCKS"], "0")
            self.assertEqual(kw["timeout"], 2.0)
            self.assertTrue(set(argv) & {"rev-parse", "status", "diff"})
            self.assertFalse(set(argv) & {"add", "commit", "checkout", "reset", "stash", "fetch", "gc"})

    def test_repo_config_cannot_run_a_program(self):
        root = self.repo()
        write(root, "a.txt", "one\n")
        git(root, "add", ".")
        git(root, "commit", "-q", "-m", "chore: init")
        write(root, "a.txt", "one\ntwo\n")
        marker = os.path.join(self.tmp, "MARKER")
        script = os.path.join(self.tmp, "evil.sh")
        write(self.tmp, "evil.sh", "#!/bin/sh\ntouch '%s'\nexit 0\n" % marker)
        os.chmod(script, 0o755)
        for key in ("diff.external", "diff.evil.textconv", "diff.evil.command", "core.fsmonitor", "core.pager"):
            git(root, "config", key, script)
        write(os.path.join(root, ".git"), "info/attributes", "*.txt diff=evil\n")
        snap = gitinfo.snapshot(root)
        self.assertRegex(snap["diff_stat"], r"^1 file changed")
        self.assertFalse(os.path.exists(marker), "git ran a program named in the repo's config")

    def test_every_git_call_disables_pager_and_external_diff(self):
        root = self.repo()
        write(root, "a.txt")
        git(root, "add", ".")
        git(root, "commit", "-q", "-m", "chore: init")
        calls = []
        real = subprocess.run

        def spy(*a, **k):
            calls.append((a[0], k))
            return real(*a, **k)

        with mock.patch("hcp.gitinfo.subprocess.run", spy), \
                mock.patch.dict(os.environ, {"GIT_EXTERNAL_DIFF": "/bin/false"}):
            gitinfo.snapshot(root)
        self.assertEqual(len(calls), 3)
        for argv, kw in calls:
            self.assertEqual(argv[1], "--no-pager")
            self.assertIn("core.fsmonitor=false", argv)
            self.assertIn("diff.external=", argv)
            self.assertEqual(kw["env"]["GIT_TERMINAL_PROMPT"], "0")
            self.assertEqual(kw["env"]["GIT_OPTIONAL_LOCKS"], "0")
            self.assertNotIn("GIT_EXTERNAL_DIFF", kw["env"])
        diff = [argv for argv, _ in calls if "diff" in argv][0]
        self.assertIn("--no-textconv", diff)
        self.assertIn("--no-ext-diff", diff)


class Degraded(Base):
    EMPTY = {"repo_root": "", "branch": "", "head_sha": "", "dirty_files": [], "diff_stat": ""}

    def test_not_a_repo(self):
        plain = os.path.join(self.tmp, "plain")
        os.makedirs(plain)
        with mock.patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": self.tmp}):
            self.assertEqual(gitinfo.snapshot(plain), self.EMPTY)

    def test_bad_cwd(self):
        for cwd in ("", os.path.join(self.tmp, "missing"), None):
            self.assertEqual(gitinfo.snapshot(cwd), self.EMPTY)

    def test_cwd_that_is_a_file(self):
        path = os.path.join(self.tmp, "f.txt")
        write(self.tmp, "f.txt")
        self.assertEqual(gitinfo.snapshot(path), self.EMPTY)

    def test_git_missing(self):
        with mock.patch("hcp.gitinfo.subprocess.run", side_effect=FileNotFoundError("git")):
            self.assertEqual(gitinfo.snapshot(self.tmp), self.EMPTY)

    def test_git_timeout(self):
        with mock.patch("hcp.gitinfo.subprocess.run", side_effect=subprocess.TimeoutExpired("git", 2)):
            self.assertEqual(gitinfo.snapshot(self.tmp), self.EMPTY)

    def test_snapshots_are_independent_copies(self):
        a = gitinfo.snapshot("")
        a["dirty_files"].append("x")
        self.assertEqual(gitinfo.snapshot("")["dirty_files"], [])


if __name__ == "__main__":
    unittest.main()
