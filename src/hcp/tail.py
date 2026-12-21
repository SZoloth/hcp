"""Bounded reverse reads of append-only JSONL transcripts.

A transcript can be gigabytes and can end in megabytes of attachment or snapshot lines with no
conversation in them. Readers here walk lines from the end of the file backwards, one chunk at a
time, stop when the caller has enough or a byte budget runs out, and skip any single line longer
than MAX_LINE without parsing it. Nothing here ever reads a whole file.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Iterator, Optional

CHUNK = 1 << 16
MAX_LINE = 1 << 20
DEFAULT_BUDGET = 32 << 20
HEAD_BYTES = 1 << 16


@dataclass
class TailStats:
    bytes_read: int = 0
    lines: int = 0
    skipped_long: int = 0
    bad_json: int = 0
    exhausted: bool = False

    @property
    def truncated(self) -> bool:
        return not self.exhausted


def reverse_lines(path: str, budget: int = DEFAULT_BUDGET, stats: Optional[TailStats] = None) -> Iterator[bytes]:
    """Yield the non-empty lines of `path` newest first, reading at most `budget` bytes.

    The last line is yielded even without a trailing newline (a writer may be mid-append; it will
    simply fail to parse). Lines longer than MAX_LINE are dropped and counted in `stats.skipped_long`.
    """
    st = stats if stats is not None else TailStats()
    with open(path, "rb") as f:
        pos = f.seek(0, os.SEEK_END)
        carry = b""
        skipping = False
        while pos > 0 and st.bytes_read < budget:
            n = min(CHUNK, pos)
            pos -= n
            f.seek(pos)
            buf = f.read(n)
            st.bytes_read += n
            if skipping:
                i = buf.rfind(b"\n")
                if i < 0:
                    continue
                buf, skipping = buf[:i + 1], False
                carry = b""
            parts = (buf + carry).split(b"\n")
            carry = parts[0]
            for line in reversed(parts[1:]):
                if len(line) > MAX_LINE:
                    st.skipped_long += 1
                elif line:
                    st.lines += 1
                    yield line
            if len(carry) > MAX_LINE:
                carry, skipping = b"", True
                st.skipped_long += 1
        if pos == 0:
            st.exhausted = True
            if carry and not skipping and len(carry) <= MAX_LINE:
                st.lines += 1
                yield carry


def parse(line: bytes, stats: Optional[TailStats] = None) -> Optional[dict]:
    """One JSONL line as a dict, or None. Invalid UTF-8 is replaced and a line nested past the
    recursion limit is bad JSON; neither is fatal."""
    try:
        obj = json.loads(line.decode("utf-8", errors="replace"))
    except (ValueError, RecursionError):
        if stats is not None:
            stats.bad_json += 1
        return None
    return obj if isinstance(obj, dict) else None


def head(path: str, n: int = HEAD_BYTES) -> bytes:
    """The first `n` bytes of a file, or b"" when it cannot be read."""
    try:
        with open(path, "rb") as f:
            return f.read(n)
    except OSError:
        return b""
