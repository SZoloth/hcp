"""python3 -m tests.fixtures seed DIR"""
from __future__ import annotations

import json
import sys

from tests.fixtures import seed


def main(argv) -> int:
    if len(argv) != 2 or argv[0] != "seed":
        sys.stderr.write("usage: python3 -m tests.fixtures seed DIR\n")
        return 2
    info = seed(argv[1], cursor=True)
    sys.stdout.write(json.dumps({k: info[k] for k in ("dir", "home", "repo", "ids", "git")}, indent=2) + "\n")
    return 0


raise SystemExit(main(sys.argv[1:]))
