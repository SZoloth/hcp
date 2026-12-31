"""examples/ are real CLI output on the fixture sandbox; they must keep matching the contract."""
import json
import os
import re
import shlex
import tempfile
import unittest
from pathlib import Path

from hcp import envelope, schema, tokens, validate
from tests.fixtures import _seed_repo, cli_env, demo, run_cli

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
LEAKS = re.compile(r"/private|/var/folders|/tmp/|/Users/alice|/home/alice")


def load(name):
    return json.loads((EXAMPLES / name).read_text(encoding="utf-8"))


class Examples(unittest.TestCase):
    def test_checkpoint_is_valid_compact_and_in_budget(self):
        cp = load("checkpoint.json")
        self.assertEqual(validate.errors(cp), [])
        self.assertLessEqual(tokens.count_json(cp), schema.MAX_TOKENS)
        self.assertEqual(cp["repo_root"], "~/code/app")
        self.assertEqual(envelope.compact(cp), cp)   # nothing empty is spelled out
        self.assertNotIn("null", json.dumps(cp))

    def test_over_budget_is_valid_but_too_big(self):
        cp = load("over-budget.json")
        self.assertEqual(validate.errors(cp), [])
        self.assertGreater(tokens.count_json(cp), schema.MAX_TOKENS)

    def test_invalid_misses_a_required_field_and_has_a_wrong_type(self):
        errs = validate.errors(load("invalid.json"))
        self.assertEqual(len(errs), 2)
        self.assertTrue(any(e.endswith(": required") for e in errs), errs)
        self.assertTrue(any("expected" in e for e in errs), errs)

    def test_handoff_markdown_matches_the_checkpoint(self):
        self.assertEqual((EXAMPLES / "HANDOFF.md").read_text(encoding="utf-8"), envelope.render_md(load("checkpoint.json")))

    def test_the_codex_command_embeds_the_handoff(self):
        argv = shlex.split((EXAMPLES / "handoff-codex.txt").read_text(encoding="utf-8"))
        self.assertEqual((argv[0], len(argv)), ("codex", 2))
        handoff = (EXAMPLES / "HANDOFF.md").read_text(encoding="utf-8").split("\n\n", 2)[2].strip()   # without its heading and how to read it
        self.assertIn(handoff, argv[1])

    def test_the_readme_opens_with_what_hcp_prints_for_the_demo_session(self):
        readme = (EXAMPLES.parent / "README.md").read_text(encoding="utf-8")
        shown = re.search(r"<!-- BEGIN DEMO -->\n```text\n(.*?)```\n<!-- END DEMO -->", readme, re.S).group(1)
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(os.path.realpath(tmp)) / "home"
            repo = home / "code" / "shop"
            repo.mkdir(parents=True)
            has_git = _seed_repo(repo, home)
            demo.write_session(home, str(repo))
            out = run_cli(["handoff", "claude_code", "--to", "codex"], env=cli_env(tmp), cwd=repo).stdout.decode("utf-8")
        if has_git:
            self.assertEqual(shown, out)

    def test_the_words_around_the_conversation_stay_few(self):
        """Every line but those of the user, the agent, the calls and the marks for what was left out."""
        readme = (EXAMPLES.parent / "README.md").read_text(encoding="utf-8")
        demo_prompt = re.search(r"<!-- BEGIN DEMO -->\n```text\n(.*?)\n```", readme, re.S).group(1)
        for text in (demo_prompt, shlex.split((EXAMPLES / "handoff-codex.txt").read_text(encoding="utf-8"))[1]):
            around = [line for line in text.split("\n") if not line.startswith("- ")]
            self.assertLessEqual(sum(map(tokens.count, around)), 120, around)

    def test_no_sandbox_path_or_real_home_leaks(self):
        for path in EXAMPLES.iterdir():
            with self.subTest(file=path.name):
                self.assertIsNone(LEAKS.search(path.read_text(encoding="utf-8")))


if __name__ == "__main__":
    unittest.main()
