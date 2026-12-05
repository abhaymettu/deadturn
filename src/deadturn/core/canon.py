"""Canonical JSON and action ids. Pure."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any


def _round(obj: Any) -> Any:
    if isinstance(obj, bool) or obj is None:
        return obj
    if isinstance(obj, float):
        return round(obj, 3)
    if isinstance(obj, dict):
        return {k: _round(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_round(v) for v in obj]
    return obj


_SURROGATE = re.compile("[\ud800-\udfff]")


MAX_DEPTH = 64  # nesting levels an event may have; a deeper line is a bad line, never a RecursionError


def shallow(obj: Any, limit: int = MAX_DEPTH) -> bool:
    """True when `obj` nests no deeper than `limit` containers (an iterative walk: it cannot overflow)."""
    stack = [(obj, 0)]
    while stack:
        x, d = stack.pop()
        if isinstance(x, (dict, list)):
            if d >= limit:
                return False
            stack.extend((v, d + 1) for v in (x.values() if isinstance(x, dict) else x))
    return True


def scrub(obj: Any) -> Any:
    """Replace each lone surrogate, at any depth, with U+FFFD: a producer that cut an emoji in half must not lose
    the event or block its source (C5a). Keys and values both."""
    if isinstance(obj, str):
        return _SURROGATE.sub("\ufffd", obj)
    if isinstance(obj, dict):
        return {scrub(k): scrub(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [scrub(v) for v in obj]
    return obj


def dumps(obj: Any) -> str:
    """One canonical line: sorted keys, no spaces, floats rounded to milliseconds, UTF-8 text, no newline."""
    return json.dumps(_round(obj), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def action_id(session: str, type_: str, key: str) -> str:
    """16 hex chars of sha256 of the JSON array [session, type, key]: one cause, one id. JSON keeps the fields
    apart, so a `|` inside a session or run name cannot make two causes share an id (C6b)."""
    return hashlib.sha256(json.dumps([session, type_, key], ensure_ascii=False).encode()).hexdigest()[:16]


def unit(seed: Any, session: str, run: str, n: int) -> float:
    """The replayable jitter draw u in [0, 1): int(sha256(seed|session|run|n)[:8], 16) / 2**32."""
    return int(hashlib.sha256(f"{seed}|{session}|{run}|{n}".encode()).hexdigest()[:8], 16) / 2**32


def cut(text: str, limit: int = 400) -> str:
    """A detail line: newlines folded, at most `limit` chars, cut to limit-3 plus '...'."""
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."
