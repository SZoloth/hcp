"""A sandbox of synthetic harness stores plus a small git repo, for tests and the verify-hcp skill."""
from __future__ import annotations

import importlib
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Dict, Optional

# harness -> (session id, context %, rate limited, seconds old). Claude is the newest and the one under pressure.
SESSIONS = {
    "claude_code": ("11111111-1111-4111-8111-111111111111", 82.0, True, 30),
    "codex": ("22222222-2222-4222-8222-222222222222", 41.0, False, 120),
    "gemini": ("33333333-3333-4333-8333-333333333333", 33.0, False, 300),
    "opencode": ("ses_44444444444444444444444444", 45.0, False, 600),
}
# Seeded only when asked (`seed(dir, cursor=True)`, which sandbox.sh does), so suites that count the four
# long-standing harnesses keep their numbers.
CURSOR_SESSION = ("55555555-5555-4555-8555-555555555555", 52.0, False, 900)
STORE_ENV = {
    "CLAUDE_CONFIG_DIR": ".claude",
    "CODEX_HOME": ".codex",
    "GEMINI_CLI_HOME": "",
    "OPENCODE_DATA_DIR": ".local/share/opencode",
    "CURSOR_DATA_DIR": ".config/Cursor",
    "ANTIGRAVITY_DATA_DIR": ".gemini/antigravity-cli",
    "DEVIN_DATA_DIR": ".local/share/devin/cli",
    "CLINE_DATA_DIR": ".cline/data",
    "ROO_DATA_DIR": ".config/Code/User/globalStorage/rooveterinaryinc.roo-cline",
    "PI_CODING_AGENT_DIR": ".pi/agent",
}


def sandbox_env(directory) -> Dict[str, str]:
    """HOME and the store env vars, all inside `directory` (its real path, as `seed` uses)."""
    home = Path(os.path.realpath(directory)) / "home"
    env = {"HOME": str(home)}
    env.update({k: str(home / v) if v else str(home) for k, v in STORE_ENV.items()})
    return env


def _git(repo: Path, home: Path, *args: str) -> None:
    env = dict(os.environ, HOME=str(home), GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_AUTHOR_NAME="Alice", GIT_AUTHOR_EMAIL="alice@example.com",
               GIT_COMMITTER_NAME="Alice", GIT_COMMITTER_EMAIL="alice@example.com",
               GIT_AUTHOR_DATE="2026-01-05T10:00:00Z", GIT_COMMITTER_DATE="2026-01-05T10:00:00Z")
    subprocess.run(["git", "-C", str(repo)] + list(args), env=env, check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)


def _seed_repo(repo: Path, home: Path) -> bool:
    (repo / "app.py").write_text("def login(token):\n    return bool(token)\n")
    if not shutil.which("git"):
        return False
    _git(repo, home, "init", "-q", "-b", "main")
    _git(repo, home, "add", "app.py")
    _git(repo, home, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "initial commit")
    (repo / "app.py").write_text("def login(token):\n    return bool(token) and len(token) > 8\n")
    return True


def seed(directory, cursor: bool = False) -> dict:
    """Create `directory`/home with a git repo at home/code/app and one session per harness for it
    (Claude Code, Codex, Gemini, OpenCode, and Cursor when `cursor` is true).

    The repo lives under the sandbox HOME, as a real one would, so its path scrubs to ~/code/app.
    `directory`/repo is a symlink to it. Returns {"dir", "home", "repo", "env", "ids", "paths", "git"}.
    Paths are real paths, so a store cwd equals what `os.getcwd()` reports inside the repo.
    """
    root = Path(os.path.realpath(directory))
    home = root / "home"
    repo = home / "code" / "app"
    repo.mkdir(parents=True, exist_ok=True)
    if not (root / "repo").exists():
        os.symlink(repo, root / "repo")
    has_git = _seed_repo(repo, home)
    now = time.time()
    paths, ids = {}, {}
    sessions = dict(SESSIONS, cursor=CURSOR_SESSION) if cursor else SESSIONS
    for harness, (sid, pct, limited, age) in sessions.items():
        writer = importlib.import_module("tests.fixtures." + harness)
        paths[harness] = writer.write_session(home, str(repo), session_id=sid, context_pct=pct,
                                              rate_limited=limited, mtime=now - age)
        ids[harness] = sid
    return {"dir": str(root), "home": str(home), "repo": str(repo), "env": sandbox_env(root),
            "ids": ids, "paths": {k: str(v) for k, v in paths.items()}, "git": has_git}


# Every variable that can point an adapter at a store outside the sandbox starts with one of these.
ENV_PREFIXES = ("HCP_", "CLAUDE_", "CODEX_", "GEMINI_", "OPENCODE_", "CURSOR_", "ANTIGRAVITY_", "DEVIN_", "AIDER_", "CLINE_", "ROO_",
                "PI_", "XDG_")
REPO_ROOT = Path(__file__).resolve().parents[2]


def cli_env(directory=None, **extra: str) -> Dict[str, str]:
    """The environment for a CLI subprocess: the real PATH, a sandbox HOME and store roots, src on PYTHONPATH."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(ENV_PREFIXES)}
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    if directory is not None:
        env.update(sandbox_env(directory))
    env.update(extra)
    return env


def run_cli(args, env: Optional[Dict[str, str]] = None, cwd=None, input: Optional[bytes] = None,
            timeout: float = 30.0) -> subprocess.CompletedProcess:
    """`python3 -m hcp ARGS`, stdout and stderr captured as bytes. Stdin is /dev/null unless `input` is given."""
    import sys
    return subprocess.run([sys.executable, "-m", "hcp"] + list(args), env=env if env is not None else cli_env(),
                          cwd=str(cwd) if cwd else None, input=input if input is not None else b"",
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)


SHELLS = ("bash", "shell", "exec", "exec_command", "run_shell_command", "run_command", "execute_command", "run", "command",
          "run_terminal_cmd", "run_terminal_cmd_v2", "run_terminal_command_v2")
EDITORS = ("edit", "write", "multiedit", "notebookedit", "apply_patch", "replace", "write_file", "write_to_file", "replace_in_file", "edit_file",
           "edit_file_v2", "search_replace", "patch", "replace_file_content", "multi_replace_file_content", "reapply", "multi_edit")


def calls(session, group: str) -> list:
    """The tool calls of the whole `session`, not only those after its newest message: its shell calls ("command"), its edits that
    worked ("edit") or its other calls that failed ("error"). `detail` is the error line that a checkpoint would show."""
    from dataclasses import replace

    from hcp import adapters
    from hcp.adapters._common import error_line
    out = []
    for e in adapters.get(session.ref.harness).load(session.ref, want={"call": 1000}).events:
        tool = e.tool.lower()
        found = "command" if tool in SHELLS else "error" if e.ok is False else "edit" if tool in EDITORS and e.ok else ""
        if found == group:
            line = error_line(e.detail) or e.detail.strip() if e.ok is False else ""
            out.append(replace(e, detail=line, text="%s: %s" % (tool, line) if found == "error" else e.text))
    return out
