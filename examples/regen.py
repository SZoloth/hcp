"""Regenerate examples/ from the real CLI on a fresh fixture sandbox.

    python3 examples/regen.py

checkpoint.json, HANDOFF.md, handoff-codex.txt and status.txt are verbatim CLI output, and the
samples in README.md are rewritten from them. The capability table there comes from hcp.capabilities. over-budget.json
is the checkpoint at --max-tokens 500 with realistic extra items appended until it no longer fits
(schema-valid, too big). invalid.json is the checkpoint with `branch` removed and
`redactions_applied` given the wrong type.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path[:0] = [ROOT, os.path.join(ROOT, "src")]

from hcp import capabilities, schema, tokens  # noqa: E402
from tests.fixtures import _seed_repo, claude_code, demo, sandbox_env, seed  # noqa: E402


def hcp(args, env, cwd) -> str:
    out = subprocess.run([sys.executable, "-m", "hcp"] + args, env=env, cwd=cwd, capture_output=True, text=True)
    if out.returncode not in (0, 1):
        raise SystemExit("hcp %s failed (%d): %s" % (" ".join(args), out.returncode, out.stderr))
    return out.stdout


def write(name: str, text: str) -> None:
    with open(os.path.join(HERE, name), "w", encoding="utf-8") as f:
        f.write(text)


def work_on(transcript: str, repo: str) -> None:
    """Put two more calls after the session's last message, before the limit that ended it."""
    r = claude_code._Rec(repo, "s")
    read = r.tool("Read", {"file_path": repo + "/app.py"}, 164_000)
    run = r.tool("Bash", {"command": "pytest -x tests/test_login.py", "description": "Rerun the login test"}, 164_000)
    calls = [read, r.result(claude_code.tool_id(read), "def login(token):"), run,
             r.result(claude_code.tool_id(run), "Exit code 1\nFAILED tests/test_login.py::test_login - assert 401 == 200", True)]
    when = os.path.getmtime(transcript)
    with open(transcript, "rb") as f:
        lines = f.read().splitlines(keepends=True)
    with open(transcript, "wb") as f:
        f.write(b"".join(lines[:-1] + [claude_code.line(c) for c in calls] + lines[-1:]))
    os.utime(transcript, (when, when))


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        s = seed(tmp, cursor=True)
        env = dict(os.environ, **sandbox_env(tmp), PYTHONPATH=os.path.join(ROOT, "src"))
        repo = s["repo"]
        work_on(s["paths"]["claude_code"], repo)
        write("status.txt", hcp(["status"], env, repo))
        write("checkpoint.json", hcp(["checkpoint", "claude_code"], env, repo))
        write("HANDOFF.md", hcp(["checkpoint", "claude_code", "--format", "md"], env, repo))
        write("handoff-codex.txt", hcp(["handoff", "claude_code", "--to", "codex", "--format", "cmd"], env, repo))
        big = json.loads(hcp(["checkpoint", "claude_code", "--max-tokens", "500"], env, repo))
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(os.path.realpath(tmp)) / "home"
        repo = home / "code" / "shop"
        repo.mkdir(parents=True)
        _seed_repo(repo, home)
        demo.write_session(home, str(repo))
        env = dict(os.environ, **sandbox_env(tmp), PYTHONPATH=os.path.join(ROOT, "src"))
        prompt = hcp(["handoff", "claude_code", "--to", "codex"], env, str(repo))
    i = 0
    while tokens.count_json(big) <= schema.MAX_TOKENS + 200:
        i += 1
        big.setdefault("files_touched", []).append("src/auth/handlers/session_%d.py" % i)
        big.setdefault("recent_commands_or_errors", []).append(
            {"cmd": "pytest -q tests/test_session_%d.py" % i, "ok": False, "error": "AssertionError: expired token accepted"})
    write("over-budget.json", json.dumps(big, indent=2, ensure_ascii=False) + "\n")
    bad = json.loads(open(os.path.join(HERE, "checkpoint.json"), encoding="utf-8").read())
    inspect = hcp(["inspect", os.path.join(HERE, "checkpoint.json")], dict(os.environ, PYTHONPATH=os.path.join(ROOT, "src")), ROOT)
    del bad["branch"]
    bad["redactions_applied"] = "twelve"
    write("invalid.json", json.dumps(bad, indent=2, ensure_ascii=False) + "\n")
    read = lambda name: open(os.path.join(HERE, name), encoding="utf-8").read()  # noqa: E731
    readme(CAPABILITIES=(None, capability_table()),
           DEMO=("text", prompt),
           STATUS=("text", "$ hcp status\n" + read("status.txt")),
           CHECKPOINT=("json", read("checkpoint.json")),
           INSPECT=("text", "$ hcp inspect checkpoint.json\n" + inspect),
           HANDOFF=("markdown", read("HANDOFF.md")))
    return 0


def capability_table() -> str:
    tiers = {"read+launch": "Read + Launch", "read+paste": "Read + Paste", "launch-only": "Launch only", "paste-only": "Paste only"}
    readers = {"live-tested": "live sessions", "fixture-verified": "fixtures only", "none": "no reader"}
    out = ["| `--to` | Harness | Capability | Reader tested on | Launch command |", "|---|---|---|---|---|"]
    for r in capabilities.matrix():
        names = ", ".join("`%s`" % n for n in [r["target"]] + r["aliases"])
        cmd = "`%s`" % " ".join(r["launch"]).replace("PROMPT", "<prompt>") if r["launch"] else "none: paste the prompt"
        out.append("| %s | %s | %s | %s | %s%s |" % (names, r["label"], tiers[r["capability"]], readers[r["reader"]], cmd,
                                                   " (answers once and exits)" if r["mode"] == "one_shot" else ""))
    return "\n".join(out)


def readme(**blocks) -> None:
    """Replace each <!-- BEGIN X --> ... <!-- END X --> block in README.md: fenced, or as it is when `lang` is None."""
    path = os.path.join(ROOT, "README.md")
    text = open(path, encoding="utf-8").read()
    for name, (lang, body) in blocks.items():
        body = body.rstrip("\n") + "\n"
        fenced = "<!-- BEGIN %s -->\n%s<!-- END %s -->" % (name, body if lang is None else "```%s\n%s```\n" % (lang, body), name)
        text, n = re.subn(r"<!-- BEGIN %s -->.*?<!-- END %s -->" % (name, name), lambda m: fenced, text, flags=re.S)
        if n != 1:
            raise SystemExit("README.md has no %s block" % name)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


if __name__ == "__main__":
    raise SystemExit(main())
