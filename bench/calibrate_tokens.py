"""Rebuild tests/data/token_calibration.json: text samples from this repo and its example envelopes,
counted by Claude (Anthropic count_tokens API, model claude-opus-5-5), o200k_base and cl100k_base.

Dev-only; needs network, `tiktoken` and ANTHROPIC_API_KEY (count_tokens is free):
    uv run --no-project --with tiktoken python bench/calibrate_tokens.py . tests/data/token_calibration.json
"""
import json, os, re, sys, time, urllib.request
import tiktoken
repo = sys.argv[1]
def ct(text):
    req = urllib.request.Request("https://api.anthropic.com/v1/messages/count_tokens",
        data=json.dumps({"model": "claude-opus-5-5", "messages": [{"role": "user", "content": text}]}).encode(),
        headers={"x-api-key": os.environ["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01", "content-type": "application/json"})
    for i in range(5):
        try:
            return json.load(urllib.request.urlopen(req, timeout=30))["input_tokens"]
        except urllib.error.HTTPError as e:
            if e.code == 429: time.sleep(2 + i * 3); continue
            raise
samples = []
def add(kind, text):
    text = text.strip("\n")
    if 40 <= len(text) <= 4000: samples.append((kind, text))
for name in ("checkpoint.json", "over-budget.json", "invalid.json"):
    obj = json.load(open(os.path.join(repo, "examples", name)))
    add("envelope", json.dumps(obj, ensure_ascii=False, separators=(",", ":")))
    for k, v in obj.items():
        if isinstance(v, (list, dict)) and v: add("envelope-field", json.dumps({k: v}, ensure_ascii=False, separators=(",", ":")))
add("markdown", open(os.path.join(repo, "examples", "HANDOFF.md")).read())
for para in re.split(r"\n\s*\n", open(os.path.join(repo, "SPEC.md")).read()):
    add("spec-prose" if not para.lstrip().startswith(("|", "```")) else "spec-table", para)
for f in ("src/hcp/tail.py", "src/hcp/model.py", "bench/bench.py"):
    src = open(os.path.join(repo, f)).read()
    for chunk in re.split(r"\n(?=def |class )", src):
        add("python", chunk[:3000])
add("schema", open(os.path.join(repo, "schemas/checkpoint.v1.json")).read()[:4000])
extra = [
 ("shell", "pytest -x tests/test_login.py::test_redirect -q && ruff check src/ && git diff --stat HEAD~3"),
 ("shell", "cd ~/work/app && npm run build 2>&1 | tail -20; docker compose -f infra/docker-compose.yml up -d db"),
 ("error", "Traceback (most recent call last):\n  File \"/srv/app/api/views.py\", line 88, in post\n    token = jwt.decode(raw, key, algorithms=[\"HS256\"])\njwt.exceptions.ExpiredSignatureError: Signature has expired"),
 ("error", "error[E0502]: cannot borrow `self.buf` as mutable because it is also borrowed as immutable\n  --> src/reader.rs:142:17"),
 ("paths", "src/components/LoginForm.tsx, src/hooks/useSession.ts, tests/e2e/login.spec.ts, packages/api-client/src/index.ts"),
 ("ids", "session 0b8f2c1e-5d1a-4c3e-9f7a-2b6d8e4f1a90 head 4f9c2a1b7e3d branch feature/JIRA-4412-retry-backoff"),
 ("unicode", "Café résumé naïve — “quoted” · 5pm (America/Denver) · 日本語のテキスト · emoji ✅🚀"),
]
for k, t in extra: add(k, t)
encs = {n: tiktoken.get_encoding(n) for n in ("o200k_base", "cl100k_base")}
base = ct("a") - 1
out = []
for kind, text in samples:
    out.append({"kind": kind, "text": text, "claude_opus_5_5": ct(text) - base,
                **{n: len(e.encode(text)) for n, e in encs.items()}})
    time.sleep(0.15)
json.dump({"about": "Real token counts for hcp.tokens calibration. claude_opus_5_5 from the count_tokens API "
           "(baseline message overhead subtracted); o200k_base and cl100k_base from tiktoken.",
           "samples": out}, open(sys.argv[2], "w"), ensure_ascii=False, indent=1)
print(len(out), "samples")
