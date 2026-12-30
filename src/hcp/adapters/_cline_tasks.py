"""The task store that Cline and its fork Roo Code share: <base>/tasks/<task-id>/.

    api_conversation_history.json   the conversation in Anthropic message shape, one JSON array
    ui_messages.json                what the sidebar shows, including token counts and API failures per request
    history_item.json               Roo Code: this task's `workspace`
    ../../state/taskHistory.json    Cline: one row per task, with `cwdOnTaskInitialization` and `modelId`

Both arrays can only be parsed whole, so a file above the byte budget is refused and the session reported as
truncated. A model without native tool calling writes a call as XML in its reply, and the result comes back as text
headed "[tool for 'x'] Result:"; both forms are read.
"""
from __future__ import annotations

import os
import re
from typing import Dict, List, NamedTuple, Optional, Tuple

from hcp import tail
from hcp.adapters._common import (HOSTILE, RATE_LIMIT, answer, app_config_dir, as_int, contained, iso_ms, json_file, json_obj,
                                  known_window, refusal, same_dir, text_of, tool_call, unquote_json, user_text)
from hcp.model import Collector, Event, Ref, Session, Signals, assistant_event, env_path, fold, home, safe_id

API_FILE, UI_FILE = "api_conversation_history.json", "ui_messages.json"
EDITORS = ("Code", "Code - Insiders", "VSCodium", "Cursor", "Windsurf")
MAX_TASKS = 500
MAX_INDEX = 8 << 20
SHELL_TOOLS = ("execute_command",)
EDIT_TOOLS = ("write_to_file", "replace_in_file", "apply_diff", "insert_content", "search_and_replace", "search_replace",
              "edit_file", "edit")
# The other tools a model may call as XML. A tag with any other name can be part of what was said.
MORE_TOOLS = ("read_file", "list_files", "search_files", "list_code_definition_names", "codebase_search", "browser_action", "web_fetch",
              "use_mcp_tool", "access_mcp_resource", "new_task", "switch_mode", "fetch_instructions", "update_todo_list")
SAY_TOOLS = {"attempt_completion": "result", "ask_followup_question": "question", "plan_mode_respond": "response"}
XML_ARGS = ("command", "path", "file_path", "result", "question", "response", "regex", "query", "url", "tool_name", "uri", "message", "action")
# Sidebar records that show that the model answered.
ANSWERS = ("text", "tool", "command", "completion_result", "followup", "plan_mode_respond")
_ENV = re.compile(r"<environment_details>.*?(?:</environment_details>|\Z)", re.S)
# In raw JSON a text that starts with the tag has a bare quote before it. A quote inside a text is escaped.
_ENV_START = re.compile(r'(?<!\\)"<environment_details>')
_ENV_CWD = re.compile(r"# Current (?:Working|Workspace) Directory \((.{1,1024}?)\) Files")
_ENV_MODEL = re.compile(r"<model>([^<\n]{1,120})</model>")
_TYPED = re.compile(r"\s*<(task|feedback|answer|user_message)>")
_RESULT = re.compile(r"\[(\w+)(?: for .*?)?\] Result:\s*", re.S)
_XML_CALL = re.compile(r"<(%s)>(.*?)(?:</\1>|\Z)" % "|".join(SHELL_TOOLS + EDIT_TOOLS + MORE_TOOLS + tuple(SAY_TOOLS)), re.S)
_OTHER_CALL = re.compile(r"<([a-z]+(?:_[a-z]+)+)>.*?(?:</\1>|\Z)", re.S)     # a tool hcp does not know: not part of what was said
_THINKING = re.compile(r"<thinking>.*?(?:</thinking>|\Z)", re.S)
_EXIT = re.compile(r"\bexit(?:ed with)?(?: exit)? code:?\s+(-?\d+)", re.I)
_DENIED = re.compile(r"\A\W*(?:The user denied|\"?status\"?\s*:\s*\"denied\")")
_FAILURE_NOTE = re.compile(r"\AThe tool execution failed with the following error:\s*(?:<error>\s*)?")
_TOLD = re.compile(r"\ACommand executed\.?[ \t]*\n(?:Exit code: -?\d+[ \t]*\n)?(?:Output:[ \t]*\n)?")     # before a command's output
_RUNNING = re.compile(r"\A\W*Command is still running")
_FAILED = re.compile(r"\A(?:The tool execution failed|\W*\"?status\"?\s*:\s*\"error\")")


class Store:
    """One extension's task folders. `home_dir` is where its command line version keeps the same layout."""

    def __init__(self, name: str, extension: str, env: str, home_dir: Optional[str] = None):
        self.name, self.extension, self.env, self.home_dir = name, extension, env, home_dir

    def bases(self) -> List[str]:
        explicit = env_path(self.env)
        if explicit:
            return [os.path.expanduser(explicit)]
        user = [os.path.join(app_config_dir(), app) for app in EDITORS] + [os.path.join(home(), ".vscode-server", "data")]
        out = [os.path.join(d, "User", "globalStorage", self.extension) for d in user]
        return out + ([os.path.join(home(), *self.home_dir.split("/"))] if self.home_dir else [])

    def root(self) -> str:
        bases = self.bases()
        return next((b for b in bases if os.path.isdir(os.path.join(b, "tasks"))), bases[0])

    def discover(self, cwd: Optional[str], limit: int) -> List[Ref]:
        found = []
        for base in self.bases():
            try:
                names = os.listdir(os.path.join(base, "tasks"))
            except OSError:
                continue
            for task in names:
                try:
                    if safe_id(task):
                        found.append((os.stat(os.path.join(base, "tasks", task, API_FILE)).st_mtime, task, base))
                except OSError:
                    continue
        found.sort(reverse=True)
        out: List[Ref] = []
        index: Dict[str, Dict[str, dict]] = {}
        for mtime, task, base in found[:MAX_TASKS]:
            if len(out) >= limit:
                break
            path = os.path.join(base, "tasks", task, API_FILE)
            if not contained(path, base):
                continue
            if base not in index:
                index[base] = _history(base)
            where = _workspace(path, base, index[base].get(task, {}))
            if same_dir(where, cwd):
                out.append(Ref(self.name, task, path, where, mtime))
        return out

    def by_id(self, session_id: str) -> Optional[Ref]:
        if not safe_id(session_id):
            return None
        for base in self.bases():
            path = os.path.join(base, "tasks", session_id, API_FILE)
            if contained(path, base):
                return Ref(self.name, session_id, path, _workspace(path, base, _history(base).get(session_id, {})), os.stat(path).st_mtime)
        return None

    def load(self, ref: Ref, budget: int, want: Optional[dict]) -> Session:
        base = os.path.dirname(os.path.dirname(os.path.dirname(ref.path)))
        scan = _Scan(want)
        size = 0
        truncated = False
        messages: list = []
        ui = json_file(os.path.join(os.path.dirname(ref.path), UI_FILE), base, budget)
        try:
            size = os.path.getsize(ref.path) if contained(ref.path, base) else 0
        except OSError:
            pass
        if scan.col.want and size:
            truncated = size > budget
            data = json_file(ref.path, base, budget)
            messages = data if isinstance(data, list) else []
        scan.signals(ui if isinstance(ui, list) else [])
        for m in reversed(messages):
            if scan.col.full():
                break
            try:
                scan.feed(m)
            except HOSTILE:
                continue
        item = _history(base).get(ref.session_id, {})
        model = item.get("modelId") if isinstance(item.get("modelId"), str) else _model(ref.path, base)
        scan.sig.context_window = known_window(model)
        goal = next((t for t in map(_first_ask, messages[:10]) if t), "") if scan.col.want.get("user") else ""
        return Session(ref=ref, signals=scan.sig, events=scan.col.events(), model=model, last_active=scan.last_active,
                       bytes_scanned=0 if truncated else size, truncated=truncated, goal=goal)


# ---- index -------------------------------------------------------------------------------------

_index_cache: Dict[str, Tuple[object, Dict[str, dict]]] = {}


def _history(base: str) -> Dict[str, dict]:
    """task id -> its row in Cline's index, {} for a store without one."""
    path = os.path.join(base, "state", "taskHistory.json")
    try:
        st = os.stat(path)
    except OSError:
        return {}
    stamp = (st.st_size, st.st_mtime_ns)
    if path not in _index_cache or _index_cache[path][0] != stamp:
        rows = json_file(path, base, MAX_INDEX)
        _index_cache[path] = (stamp, {r["id"]: r for r in (rows if isinstance(rows, list) else [])
                                      if isinstance(r, dict) and isinstance(r.get("id"), str)})
    return _index_cache[path][1]


def _workspace(path: str, base: str, item: dict) -> str:
    """The directory a task ran in: from the index, from the task's own row, or from the first prompt's context block."""
    own = json_file(os.path.join(os.path.dirname(path), "history_item.json"), base, 1 << 20)
    for row in (item, own if isinstance(own, dict) else {}):
        for key in ("cwdOnTaskInitialization", "workspace"):
            if isinstance(row.get(key), str) and os.path.isabs(row[key]):
                return row[key]
    # In the head of a JSON array the text is still escaped. An attached file can hold the same heading, so only the
    # extension's own context block counts.
    head = tail.head(path).decode("utf-8", errors="replace")
    start = _ENV_START.search(head)
    end = head.find("</environment_details>", start.end()) if start else -1
    m = _ENV_CWD.search(head, start.end(), end if end >= 0 else len(head)) if start else None
    where = unquote_json(m.group(1)) if m else ""
    return where if os.path.isabs(where) else ""


def _model(path: str, base: str) -> str:
    """The newest model Roo Code named in a context block near the end of the conversation."""
    if not contained(path, base):
        return ""
    try:
        with open(path, "rb") as f:
            f.seek(max(0, os.fstat(f.fileno()).st_size - tail.HEAD_BYTES))
            found = _ENV_MODEL.findall(f.read(tail.HEAD_BYTES).decode("utf-8", errors="replace"))
    except OSError:
        return ""
    return unquote_json(found[-1]) if found else ""


# ---- conversation ------------------------------------------------------------------------------

class Result(NamedTuple):
    id: str       # the native tool_use id, "" for a result that came back as text
    tool: str     # the tool named in the text form, "" for a native one
    text: str
    failed: bool


def _typed(text: str) -> str:
    """The human's words in a tool result or a wrapped prompt, "" when it holds none.

    The extension puts the tag first, or right after its own sentence about feedback. The same tag further in is
    quoted from somewhere, such as a file that the user attached or edited."""
    if text.lstrip().startswith("The user "):
        sentence, _, text = text.lstrip().partition("\n")
        if "feedback" not in sentence:
            return ""
    m = _TYPED.match(text)
    return user_text(text[m.end():].partition("</%s>" % m.group(1))[0]) if m else ""


def _split(message: dict) -> Tuple[List[str], List[Result]]:
    """(texts, tool results) of a user message. Every block after a "Result:" heading is that tool's output, up to
    the next heading or the context block."""
    content = message.get("content")
    texts: List[str] = []
    results: List[Result] = []
    in_text = False     # the newest result came as text, so the next block may continue it
    for part in [{"type": "text", "text": content}] if isinstance(content, str) else content if isinstance(content, list) else []:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "tool_result":
            in_text = False
            results.append(Result(str(part.get("tool_use_id") or ""), "", _ENV.sub("", text_of(part.get("content"))),
                                  part.get("is_error") is True))
        elif part.get("type") == "text" and isinstance(part.get("text"), str):
            text = part["text"]
            m = _RESULT.match(text)
            if m:
                results.append(Result("", m.group(1), text[m.end():], False))
                in_text = True
            elif in_text and not text.lstrip().startswith("<environment_details>"):
                results[-1] = results[-1]._replace(text=(results[-1].text + "\n" + text).lstrip())
            else:
                in_text = False
                texts.append(_ENV.sub("", text).strip())
    return [t for t in texts if t], results


def _first_ask(message: object) -> str:
    if not isinstance(message, dict) or message.get("role") != "user":
        return ""
    try:
        return _asks(_split(message)[0])
    except HOSTILE:
        return ""


def _asks(texts: List[str]) -> str:
    """The user's own words among a message's texts. The extension heads its own notes with a [TAG]."""
    out = [_typed(t) or ("" if t.startswith("[") else user_text(t.partition("<file_content")[0])) for t in texts]
    return " ".join(t for t in out if t)


def _calls(message: dict) -> Tuple[str, List[Tuple[str, str, dict]]]:
    """(visible text, [(id, tool, args)]) of an assistant message."""
    content = message.get("content")
    calls = []
    for part in content if isinstance(content, list) else []:
        if isinstance(part, dict) and part.get("type") == "tool_use":
            calls.append((str(part.get("id") or ""), str(part.get("name") or ""), json_obj(part.get("input"))))
    text = _THINKING.sub("", text_of(content))
    if not calls:
        for m in _XML_CALL.finditer(text):
            args = {}
            for key in XML_ARGS:
                _, opened, rest = m.group(2).partition("<%s>" % key)
                value, closed, _ = rest.partition("</%s>" % key)
                if opened and closed:
                    args[key] = value.strip()
            calls.append(("", m.group(1), args))
    return _OTHER_CALL.sub("", _XML_CALL.sub("", text)).strip(), calls


class _Scan:
    """State of one newest-first pass over a task."""

    def __init__(self, want: Optional[dict]):
        self.col = Collector(want)
        self.sig = Signals()
        self.results: List[Result] = []
        self.last_active = ""

    def signals(self, ui: list) -> None:
        """Context size, and a failure that the model has not answered after, from the newest sidebar records."""
        answered = False
        for m in reversed(ui):
            if not isinstance(m, dict):
                continue
            if not self.last_active:
                self.last_active = iso_ms(m.get("ts"))
            kind = m.get("say") or m.get("ask")
            text = m.get("text") if isinstance(m.get("text"), str) else ""
            if kind in ANSWERS and m.get("partial") is not True:
                answered = True
                continue
            if kind == "api_req_started":
                req = json_obj(text)
                keys = ["tokensIn", "tokensOut"] + ([] if req.get("apiProtocol", m.get("apiProtocol")) == "openai" else ["cacheWrites", "cacheReads"])
                total = sum(as_int(req.get(k)) for k in keys)      # with the openai protocol tokensIn holds the cached ones
                if total > 0:
                    self.sig.context_tokens = total
                    return
                text = str(req.get("streamingFailedMessage") or "")
            elif kind == "condense_context" and isinstance(m.get("contextCondense"), dict):
                self.sig.context_tokens = as_int(m["contextCondense"].get("newContextTokens")) or None
                return
            elif kind not in ("api_req_failed", "error", "api_req_retry_delayed"):
                continue
            # A plain "error" is about a tool call, and may name a file such as rate-limit.ts.
            if RATE_LIMIT.search(text) and kind != "error" and not answered and not self.sig.rate_limited:
                self.sig.rate_limited, self.sig.rate_limit_note = True, fold(text, 160)
                self.sig.rate_limited_at = iso_ms(m.get("ts")) or None

    def feed(self, message: object) -> None:
        if not isinstance(message, dict):
            return
        if message.get("role") == "user":
            texts, results = _split(message)
            self.col.add(Event("user", _asks(texts)))
            self.results = results
        elif message.get("role") == "assistant":
            text, calls = _calls(message)
            spoke = max((n for n, (_, tool, _) in enumerate(calls) if tool in SAY_TOOLS), default=-1)
            for n, ((_, tool, args), result) in reversed(list(enumerate([(c, self._result(c)) for c in calls]))):
                self._tool(tool, args, result, after=n > spoke)
            said = [str(args.get(SAY_TOOLS[tool]) or "") for _, tool, args in calls if tool in SAY_TOOLS]
            self.col.add(assistant_event("\n\n".join(t for t in [text] + said if t)))
            self.results = []

    def _result(self, call: Tuple[str, str, dict]) -> Optional[Result]:
        for r in self.results:
            if (r.id == call[0]) if r.id else (r.tool == call[1]):
                self.results.remove(r)
                return r
        return None

    def _tool(self, tool: str, args: dict, result: Optional[Result], after: bool) -> None:
        text = result.text if result else ""
        # The extension words these tools' results itself. Any other result can be a file that holds the same words.
        denied = tool in SHELL_TOOLS + EDIT_TOOLS and bool(_DENIED.match(text))
        if denied:
            self.col.add(refusal(tool, args, _typed(text)))
        elif tool == "ask_followup_question":
            self.col.add(answer(args.get("question"), _typed(text)))
        elif tool in SAY_TOOLS:
            self.col.add(Event("user", _typed(text)))
        if not after and not self.col.calls_only:     # a message, or a call made before one
            return
        ok = None if result is None or _RUNNING.match(text) else not (denied or result.failed or _FAILED.match(text))
        pending, ran = ok is None, False
        if ok and tool in SHELL_TOOLS:
            code = _EXIT.search(text.split("Output:", 1)[0][:600])     # the extension's words, not the command's
            ok, ran = int(code.group(1)) == 0 if code else None, code is not None
            text = _TOLD.sub("", text)
        self.col.add(tool_call(tool, args, ok, _FAILURE_NOTE.sub("", text) if ok is False else text, pending, started=pending and result is not None, ran=ran))
