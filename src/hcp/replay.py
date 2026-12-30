"""Experimental bounded positional replay over the existing session readers."""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import asdict
from pathlib import PurePath
from typing import List, Optional, Tuple

from hcp import envelope, gitinfo, tokens
from hcp.envelope import scrub_answer
from hcp.model import GAP, SCRUB_CHARS, Session, fold, said
from hcp.scrub import Scrubber

PAGE_SIZE = 16
MANIFEST_TOKENS = 500
PAGE_TOKENS = 2000
FRAGMENT_FIELDS = ("text", "detail", "tool")
_INDEX_RESERVE = 45
_MIN_PREVIEW = 48


def dumps(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n"


def _cost(value: dict) -> int:
    return tokens.count(dumps(value))


def parse_range(value: Optional[str]) -> Optional[Tuple[int, int]]:
    if value is None:
        return None
    match = re.fullmatch(r"([1-9][0-9]{0,5})\.\.([1-9][0-9]{0,5})", value)
    if not match:
        raise ValueError("--range expects two positive positions, A..B")
    start, end = map(int, match.groups())
    if end < start or end - start >= PAGE_SIZE:
        raise ValueError("--range must be ascending and span at most %d positions" % PAGE_SIZE)
    return start, end


class View:
    def __init__(self, session: Session):
        scrub = Scrubber(home=os.path.expanduser("~"))
        # Scrub whole records before using them in an index, predicate, or bounded preview.
        self.rows = [
            {**scrub.walk(asdict(event)), "position": position}
            for position, event in enumerate(session.events, start=1)
        ]
        for row, event in zip(self.rows, session.events):
            # Some credential labels only match when the entire output is on one line.
            for field in ("text", "detail"):
                flat = scrub(fold(getattr(event, field)))
                if flat != fold(row[field]):
                    row[field] = flat
            if row["answer"]:
                row["text"] = scrub_answer(row["text"], scrub)
        self.meta = scrub.walk({"session_id": session.ref.session_id, "source_harness": session.ref.harness})
        self.incomplete = session.truncated or any(
            row["kind"] == GAP or row["text"].endswith(("too long to check for secrets, was left out)", "too long to check for secrets, left out)"))
            or row["detail"].endswith("too long to check for secrets, left out)")
            for row in self.rows
        )
        self.goal = next((scrub(event.text) for event in said("user", session.goal) if event.kind == "user" and not event.answer), "")
        if not self.goal:
            self.goal = next((row["text"] for row in self.rows if row["kind"] == "user" and not row["answer"]), "")
        stable = json.dumps([self.meta, self.rows, self.incomplete, self.goal], sort_keys=True)
        self.snapshot = hashlib.sha256(stable.encode("utf-8")).hexdigest()[:24]
        self.header = {**self.meta, "snapshot": self.snapshot, "positions": len(self.rows), "incomplete": self.incomplete}

    def manifest(self, where: str) -> dict:
        scrub = Scrubber(home=os.path.expanduser("~"))
        git = gitinfo.snapshot(where)
        result = {
            **self.header,
            "pull": "hcp events %s --snapshot %s" % (self.meta["session_id"], self.snapshot),
            "index": [],
        }
        budget = MANIFEST_TOKENS - _INDEX_RESERVE
        goal_pos = next((r["position"] for r in self.rows if r["kind"] == "user" and not r["answer"] and r["text"] == self.goal), None)
        if self.goal and len(self.goal) <= SCRUB_CHARS:
            self._offer_str(result, "goal", scrub(self.goal), min(_cost(result) + 120, budget), scrub)
        latest_user = next((r for r in reversed(self.rows) if r["kind"] == "user"), None)
        latest_user_pos = latest_user["position"] if latest_user else None
        if latest_user and latest_user_pos != goal_pos:
            self._offer_row(result, "latest_user", latest_user, min(_cost(result) + 120, budget), scrub)
        user_budget = min(_cost(result) + 100, budget)
        extras = []
        for row in reversed(self.rows):
            if row["kind"] != "user" or row["position"] in (latest_user_pos, goal_pos):
                continue
            item = {"position": row["position"], "text": row["text"]}
            trial = [item] + extras
            if _cost({**result, "user_turns": trial}) <= user_budget:
                extras = trial
                continue
            cut = self._fit_text(row["text"], lambda t: _cost({**result, "user_turns": [{"position": row["position"], "text": t}] + extras}) <= user_budget, scrub)
            if cut:
                extras = [{"position": row["position"], "text": cut}] + extras
        if extras:
            result["user_turns"] = extras
        latest_assistant = next((r for r in reversed(self.rows) if r["kind"] == "assistant"), None)
        if latest_assistant:
            self._offer_row(result, "latest_assistant", latest_assistant, budget, scrub)
        latest_failure = next((r for r in reversed(self.rows) if r["kind"] == "call" and r["ok"] is False), None)
        if latest_failure:
            self._offer_row(result, "latest_failure", latest_failure, budget, scrub)
        for key, text in (("branch", git["branch"]), ("head_sha", git["head_sha"])):
            if text and len(text) <= SCRUB_CHARS:
                self._offer(result, key, scrub(text), budget)
        if git["dirty_files"]:
            self._offer(result, "dirty_files", scrub.walk(git["dirty_files"][:4]), budget)
        for row in reversed(self.rows):
            label = "failure" if row["kind"] == "call" and row["ok"] is False else row["kind"]
            result["index"].insert(0, [row["position"], label])
            if _cost(result) > MANIFEST_TOKENS:
                result["index"].pop(0)
                break
        return result

    @staticmethod
    def _offer(result: dict, key: str, value: object, limit: int) -> None:
        result[key] = value
        if _cost(result) > limit:
            del result[key]

    @classmethod
    def _fit_text(cls, text: str, fits, scrub: Scrubber) -> str:
        if fits(text):
            return text
        length = envelope._longest(lambda k: fits(envelope._middle_out(text, k)), _MIN_PREVIEW, len(text))
        while length >= _MIN_PREVIEW:
            cut = scrub(envelope._middle_out(text, length))
            if fits(cut):
                return cut
            length -= 12
        return ""

    @classmethod
    def _offer_str(cls, result: dict, key: str, text: str, limit: int, scrub: Scrubber) -> None:
        fit = cls._fit_text(text, lambda t: _cost({**result, key: t}) <= limit, scrub)
        if fit:
            result[key] = fit

    @classmethod
    def _offer_row(cls, result: dict, key: str, row: dict, limit: int, scrub: Scrubber) -> None:
        fit = cls._fit_text(row["text"], lambda t: _cost({**result, key: {"position": row["position"], "text": t}}) <= limit, scrub)
        if fit:
            result[key] = {"position": row["position"], "text": fit}

    def page(self, selection: Optional[Tuple[int, int]], file: Optional[str],
             failures: bool, before: Optional[int], where: str, details: bool = False) -> dict:
        rows = self.rows
        if selection:
            start, end = selection
            rows = rows[start - 1:end]
        if before is not None:
            rows = [row for row in rows if row["position"] < before]
        if failures:
            rows = [row for row in rows if row["kind"] == "call" and row["ok"] is False]
        if file is not None:
            rows = self._file(rows, file, where)
        result = {**self.header, "events": [], "next_before": None}
        for idx, row in enumerate(reversed(rows[-PAGE_SIZE:])):
            preview = dict(row)
            if not details:
                preview.update(detail="", detail_available=bool(row["detail"]))
            omitted = []
            for field in sorted(FRAGMENT_FIELDS, key=lambda f: len(preview[f]), reverse=True):
                if _cost({**result, "events": [preview], "next_before": row["position"]}) <= PAGE_TOKENS:
                    break
                preview[field] = ""
                omitted.append(field)
                preview["fragment_fields"] = omitted
            cursor = row["position"] if idx + 1 < len(rows) else None
            trial = {**result, "events": [preview] + result["events"], "next_before": cursor}
            if _cost(trial) > PAGE_TOKENS:
                break
            result = trial
        return result

    def fragment(self, position: int, field: str, offset: int) -> dict:
        text = self.rows[position - 1][field]
        if offset > len(text):
            raise ValueError("the offset is outside this field")
        result = {**self.header, "position": position, "field": field, "offset": offset, "text": "", "next_offset": None}
        lo, hi = offset, len(text)
        while lo < hi:
            end = (lo + hi + 1) // 2
            trial = {**result, "text": text[offset:end], "next_offset": end if end < len(text) else None}
            if _cost(trial) <= PAGE_TOKENS:
                lo = end
                result = trial
            else:
                hi = end - 1
        return result

    @staticmethod
    def _file(rows: List[dict], file: str, where: str) -> List[dict]:
        scrub = Scrubber(home=os.path.expanduser("~"))
        path = PurePath(file)
        absolute = os.path.normpath(os.path.join(where, str(path)))
        relative = os.path.relpath(absolute, where)
        terms = sorted({scrub(str(path)), scrub(absolute), scrub(relative), scrub("./" + relative)} - {"", ".", "./."})
        if not terms:
            return []
        boundary = r"[\w./~\\-]"
        match = re.compile(r"(?<!" + boundary + r")(?:" + "|".join(map(re.escape, terms)) + r")(?![\w/~\\-]|\.[\w.])")
        return [row for row in rows if match.search(row["text"]) or match.search(row["detail"])]
