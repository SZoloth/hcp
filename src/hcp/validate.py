"""A small JSON Schema validator for the keywords `schema.SCHEMA` uses.

Supported: type (one name or a list; "integer" excludes booleans), const, enum, required,
properties, additionalProperties false, items, maxLength, minimum, pattern.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Tuple

from hcp import schema, tokens

_TYPES: Dict[str, Callable[[Any], bool]] = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "boolean": lambda v: isinstance(v, bool),
    "null": lambda v: v is None,
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
}


def _check(value: Any, spec: dict, path: str, out: List[str]) -> None:
    types = spec.get("type")
    if types is not None:
        names = types if isinstance(types, list) else [types]
        if not any(_TYPES[n](value) for n in names):
            out.append("%s: expected %s, got %s" % (path, "|".join(names), type(value).__name__))
            return
    if "const" in spec and value != spec["const"]:
        out.append("%s: must equal %r" % (path, spec["const"]))
    if "enum" in spec and value not in spec["enum"]:
        out.append("%s: %r is not one of %s" % (path, value, ", ".join(map(repr, spec["enum"]))))
    if isinstance(value, str):
        if "maxLength" in spec and len(value) > spec["maxLength"]:
            out.append("%s: %d characters, max %d" % (path, len(value), spec["maxLength"]))
        if "pattern" in spec and not re.search(spec["pattern"], value):
            out.append("%s: does not match %s" % (path, spec["pattern"]))
    if _TYPES["number"](value) and "minimum" in spec and value < spec["minimum"]:
        out.append("%s: %s is below the minimum %s" % (path, value, spec["minimum"]))
    if isinstance(value, dict):
        props = spec.get("properties", {})
        for key in spec.get("required", []):
            if key not in value:
                out.append("%s/%s: required" % (path, key))
        for key, item in value.items():
            if key in props:
                _check(item, props[key], "%s/%s" % (path, key), out)
            elif spec.get("additionalProperties") is False:
                out.append("%s/%s: unexpected field" % (path, key))
    if isinstance(value, list) and "items" in spec:
        for i, item in enumerate(value):
            _check(item, spec["items"], "%s/%d" % (path, i), out)


def errors(obj: Any) -> List[str]:
    out: List[str] = []
    _check(obj, schema.SCHEMA, "", out)
    return [e if not e.startswith(":") else "(root)" + e for e in out]


def breakdown(obj: dict) -> List[Tuple[str, int]]:
    """Tokens per top-level key, counting the key and its value, in schema key order."""
    order = list(schema.SCHEMA["properties"])
    keys = sorted(obj, key=lambda k: (order.index(k) if k in order else len(order), k))
    return [(k, tokens.count('"%s":' % k) + tokens.count_json(obj[k])) for k in keys]
