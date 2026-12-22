"""python3 -m tests.fixtures seed DIR            the five long-standing stores and a repo
python3 -m tests.fixtures add DIR NAME...     one session of each named harness, for the repo in a seeded DIR"""
from __future__ import annotations

import importlib
import json
import os
import sys

from tests.fixtures import seed


def main(argv) -> int:
    if len(argv) > 2 and argv[0] == "add":
        home = os.path.join(os.path.realpath(argv[1]), "home")
        for name in argv[2:]:
            importlib.import_module("tests.fixtures." + name).write_session(home, os.path.join(home, "code", "app"),
                                                                            session_id="66666666-6666-4666-8666-666666666666")
        return 0
    if len(argv) != 2 or argv[0] != "seed":
        sys.stderr.write(__doc__ + "\n")
        return 2
    info = seed(argv[1], cursor=True)
    sys.stdout.write(json.dumps({k: info[k] for k in ("dir", "home", "repo", "ids", "git")}, indent=2) + "\n")
    return 0


raise SystemExit(main(sys.argv[1:]))
