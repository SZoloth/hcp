"""The one session that the fixtures of the newer adapters all tell, so one test can check them the same way."""
from __future__ import annotations

SECRETS = {
    "anthropic": "sk-ant-api03-" + "A" * 40,
    "github": "ghp_" + "b" * 36,
    "aws": "AKIA" + "ABCDEFGHIJKLMNOP",
    "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJhbGljZSJ9.c2lnbmF0dXJlMTIzNDU2Nzg5",
}
MODEL, WINDOW = "claude-sonnet-4-5", 200_000
BASE_S = 1767607200          # 2026-01-05T10:00:00Z
GOAL = "Fix the failing login tests. My key is %s and AWS id %s" % (SECRETS["anthropic"], SECRETS["aws"])
SECOND = "Also rename the helper in src/auth.py and keep the API stable"
THIRD = "Now run the tests again and show me the result"
FAILED_COMMAND = "pytest -q tests/test_login.py"
FAILED_OUTPUT = "FAILED tests/test_login.py::test_token - AssertionError: bad token Bearer %s\n1 failed in 0.12s" % SECRETS["jwt"]
PASSED_COMMAND = "git status --short"
PASSED_OUTPUT = " M src/auth.py\n token=%s" % SECRETS["github"]
EDITED = "src/auth.py"
PLAN, MIDDLE = "I'll run the tests first.", "Renamed the helper and checked the tree."
LAST = "test_token still fails on the expiry check. Next I'll compare the clocks in src/auth.py."
RATE_LIMIT_TEXT = "429 Too Many Requests: rate limit exceeded, try again later"


def used(context_pct: float) -> int:
    return max(1, int(round(context_pct / 100.0 * WINDOW)))
