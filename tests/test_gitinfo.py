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


def spy_git(fn, *args):
    """Run `fn(*args)` and return (argv, kwargs) of every `git` process it started."""
    calls = []
    real = subprocess.Popen

    def spy(*a, **k):
        calls.append((a[0], k))
        return real(*a, **k)

    with mock.patch("hcp.gitinfo.subprocess.Popen", spy):
        fn(*args)
    return calls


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

    def test_a_slow_status_keeps_the_commit_and_branch(self):
        real = gitinfo._finish

        def slow_status(proc, deadline):
            out = real(proc, deadline)
            return None if proc is not None and "status" in proc.args else out
        root = self.repo()
        write(root, "a.txt")
        git(root, "add", "a.txt")
        git(root, "commit", "-q", "-m", "chore: init")
        write(root, "changed.txt")
        want = gitinfo.snapshot(root)
        with mock.patch("hcp.gitinfo._finish", side_effect=slow_status):
            snap = gitinfo.snapshot(root)
        self.assertTrue(snap["head_sha"])
        self.assertEqual((snap["head_sha"], snap["branch"]), (want["head_sha"], want["branch"]))
        self.assertEqual((snap["dirty_files"], snap["diff_stat"]), ([], gitinfo.UNREAD))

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
        calls = spy_git(gitinfo.snapshot, root)
        self.assertEqual(len(calls), 2)
        for argv, kw in calls:
            self.assertEqual(kw["env"]["GIT_OPTIONAL_LOCKS"], "0")
            self.assertTrue(set(argv) & {"status", "diff"})
            self.assertFalse(set(argv) & {"add", "commit", "checkout", "reset", "stash", "fetch", "gc"})

    def test_two_git_processes_run_at_once(self):
        root = self.repo()
        write(root, "a.txt")
        order = []
        real_start, real_finish = gitinfo._start, gitinfo._finish
        with mock.patch("hcp.gitinfo._start", lambda *a: order.append("start") or real_start(*a)), \
                mock.patch("hcp.gitinfo._finish", lambda *a: order.append("finish") or real_finish(*a)):
            gitinfo.snapshot(root)
        self.assertEqual(order, ["start", "start", "finish", "finish"])

    def test_git_dir_in_the_environment_asks_git_for_the_root(self):
        root = self.repo()
        write(root, "a.txt")
        elsewhere = os.path.join(self.tmp, "elsewhere")
        os.makedirs(elsewhere)
        with mock.patch.dict(os.environ, {"GIT_DIR": os.path.join(root, ".git"), "GIT_WORK_TREE": root}):
            calls = []
            real = subprocess.Popen

            def spy(*a, **k):
                calls.append(a[0])
                return real(*a, **k)

            with mock.patch("hcp.gitinfo.subprocess.Popen", spy):
                snap = gitinfo.snapshot(elsewhere)
        self.assertEqual(snap["repo_root"], root)
        self.assertEqual(snap["dirty_files"], ["?? a.txt"])
        self.assertTrue(any("rev-parse" in argv for argv in calls))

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
        with mock.patch.dict(os.environ, {"GIT_EXTERNAL_DIFF": "/bin/false"}):
            calls = spy_git(gitinfo.snapshot, root)
        self.assertEqual(len(calls), 2)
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

    def commit_all(self, root):
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "chore: init")

    def test_renames_print_old_then_new(self):
        root = self.repo()
        write(root, "old name.txt", "a\nb\nc\nd\ne\n")
        self.commit_all(root)
        git(root, "mv", "old name.txt", "new.txt")
        snap = gitinfo.snapshot(root)
        self.assertEqual(snap["dirty_files"], ['R  "old name.txt" -> new.txt'])
        self.assertRegex(snap["diff_stat"], r"^1 file changed")

    def test_paths_are_quoted_as_git_status_short_quotes_them(self):
        root = self.repo()
        names = ["with space.txt", "tab\there.txt", 'say "hi".txt', "back\\slash.txt", "café 日本.txt", "plain.txt"]
        for name in names:
            write(root, name)
        self.commit_all(root)
        for name in names:
            write(root, name, "changed\n")
        write(root, "new file.txt")
        expected = subprocess.run(["git", "-c", "core.quotepath=off", "status", "--porcelain=v1", "--untracked-files=normal"],
                                  cwd=root, check=True, capture_output=True).stdout.decode().splitlines()
        self.assertIn(' M "with space.txt"', expected)
        self.assertEqual(gitinfo.snapshot(root)["dirty_files"], expected)

    def test_each_kind_of_entry_matches_porcelain_v1(self):
        root = self.repo()
        for name in ("mod.txt", "gone.txt", "staged.txt", "link.txt"):
            write(root, name, "one\ntwo\nthree\n")
        self.commit_all(root)
        write(root, "mod.txt", "changed\n")
        os.remove(os.path.join(root, "gone.txt"))
        write(root, "staged.txt", "changed\n")
        git(root, "add", "staged.txt")
        write(root, "added.txt")
        git(root, "add", "added.txt")
        write(root, "untracked.txt")
        os.remove(os.path.join(root, "link.txt"))
        os.symlink("mod.txt", os.path.join(root, "link.txt"))
        expected = subprocess.run(["git", "status", "--porcelain=v1", "--untracked-files=normal"], cwd=root, check=True,
                                  capture_output=True).stdout.decode().splitlines()
        self.assertEqual(len(expected), 6)
        self.assertEqual(gitinfo.snapshot(root)["dirty_files"], expected)

    def test_merge_conflicts_show_as_unmerged(self):
        root = self.repo()
        write(root, "c.txt", "base\n")
        self.commit_all(root)
        git(root, "checkout", "-q", "-b", "other")
        write(root, "c.txt", "other\n")
        git(root, "commit", "-q", "-am", "chore: other")
        git(root, "checkout", "-q", "main")
        write(root, "c.txt", "main\n")
        git(root, "commit", "-q", "-am", "chore: main")
        subprocess.run(["git"] + IDENT + ["merge", "other"], cwd=root, capture_output=True)
        snap = gitinfo.snapshot(root)
        self.assertEqual(snap["dirty_files"], ["UU c.txt"])

    def test_a_worktree_whose_git_is_a_file(self):
        root = self.repo()
        write(root, "a.txt")
        self.commit_all(root)
        linked = os.path.join(self.tmp, "linked")
        git(root, "worktree", "add", "-q", linked, "-b", "side")
        write(linked, "b.txt")
        self.assertTrue(os.path.isfile(os.path.join(linked, ".git")))
        snap = gitinfo.snapshot(linked)
        self.assertEqual((snap["repo_root"], snap["branch"], snap["dirty_files"]), (linked, "side", ["?? b.txt"]))

    def test_a_symlinked_directory_reports_the_real_root(self):
        root = self.repo()
        write(root, "a.txt")
        link = os.path.join(self.tmp, "link")
        os.symlink(root, link)
        self.assertEqual(gitinfo.snapshot(link)["repo_root"], root)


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
        with mock.patch("hcp.gitinfo.subprocess.Popen", side_effect=FileNotFoundError("git")):
            self.assertEqual(gitinfo.snapshot(self.tmp), self.EMPTY)

    def test_git_timeout(self):
        proc = mock.MagicMock()
        proc.communicate.side_effect = subprocess.TimeoutExpired("git", 2)
        proc.pid = 4242
        with mock.patch("hcp.gitinfo.subprocess.Popen", return_value=proc), \
                mock.patch("hcp.gitinfo._toplevel", return_value=self.tmp), \
                mock.patch("hcp.gitinfo.os.killpg") as killpg, mock.patch.object(gitinfo.os, "name", "posix"):
            snap = gitinfo.snapshot(self.tmp)
        self.assertEqual(snap, dict(self.EMPTY, repo_root=self.tmp, diff_stat=gitinfo.UNREAD))   # and says what is missing
        killpg.assert_called_with(4242, gitinfo.signal.SIGKILL)   # the whole group, so a wrapper's child dies too

    def test_a_directory_git_rejects_gives_nothing(self):
        proc = mock.MagicMock(returncode=128)
        proc.communicate.return_value = (b"", b"")
        with mock.patch("hcp.gitinfo.subprocess.Popen", return_value=proc), \
                mock.patch("hcp.gitinfo._toplevel", return_value=self.tmp):
            self.assertEqual(gitinfo.snapshot(self.tmp), self.EMPTY)

    def test_snapshots_are_independent_copies(self):
        a = gitinfo.snapshot("")
        a["dirty_files"].append("x")
        self.assertEqual(gitinfo.snapshot("")["dirty_files"], [])


class Parse(unittest.TestCase):
    def test_header_and_entries(self):
        text = "\0".join(["# branch.oid " + "a" * 40, "# branch.head main", "# branch.upstream origin/main", "# branch.ab +1 -0",
                         "1 .M N... 100644 100644 100644 " + "b" * 40 + " " + "b" * 40 + " a b.txt",
                         "2 R. N... 100644 100644 100644 " + "c" * 40 + " " + "c" * 40 + " R100 new.txt", "old.txt",
                         "u UU N... 100644 100644 100644 100644 " + "d" * 40 + " " + "e" * 40 + " " + "f" * 40 + " c.txt",
                         "? u.txt", ""])
        self.assertEqual(gitinfo._parse(text), ("main", "a" * 12, [' M "a b.txt"', "R  old.txt -> new.txt", "UU c.txt", "?? u.txt"]))

    def test_detached_and_unborn_have_no_branch_or_sha(self):
        self.assertEqual(gitinfo._parse("# branch.oid " + "a" * 40 + "\0# branch.head (detached)\0"), ("", "a" * 12, []))
        self.assertEqual(gitinfo._parse("# branch.oid (initial)\0# branch.head trunk\0"), ("trunk", "", []))

    def test_a_truncated_rename_does_not_raise(self):
        entry = "2 R. N... 100644 100644 100644 " + "c" * 40 + " " + "c" * 40 + " R100 new.txt"
        self.assertEqual(gitinfo._parse(entry)[2], ["R   -> new.txt"])

    def test_quote(self):
        self.assertEqual(gitinfo._quote("plain/é.txt"), "plain/é.txt")
        self.assertEqual(gitinfo._quote("a b"), '"a b"')
        self.assertEqual(gitinfo._quote('q"\\\t\n\x01\x7f'), '"q\\"\\\\\\t\\n\\001\\177"')


if __name__ == "__main__":
    unittest.main()
