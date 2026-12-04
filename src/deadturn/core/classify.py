"""Death classifier: (error, exit, signal, oom) -> (class, retryable). First match wins. Pure."""

from __future__ import annotations

import re

from .policy import EXIT_CLASS, SIGNAL_CLASS, Policy

_CACHE: dict[str, "re.Pattern[str]"] = {}


def _rx(pattern: str) -> "re.Pattern[str]":
    rx = _CACHE.get(pattern)
    if rx is None:
        rx = _CACHE[pattern] = re.compile(pattern, re.IGNORECASE)
    return rx


def classify(error: str | None, exit: int | None = None, signal: int | None = None, oom: bool | None = None,
             policy: Policy | None = None) -> tuple[str, bool]:
    p = policy or Policy()
    text = error or ""
    # 1. Structured kernel evidence beats any text.
    if oom is True:
        return "oom", True
    # 2. Transient-first: a challenge page arrives as a 403 and must not read as auth.
    for cls, pattern in p.transient:
        if _rx(pattern).search(text):
            return cls, True
    # 3. Fail-closed: a retry cannot fix these.
    for cls, pattern in p.fail_closed:
        if _rx(pattern).search(text):
            return cls, False
    # 4. Retryable, in order; exit codes and signals join their class.
    for cls, pattern in p.retryable:
        if _rx(pattern).search(text) or (exit is not None and EXIT_CLASS.get(exit) == cls) or \
                (signal is not None and SIGNAL_CLASS.get(signal) == cls):
            return cls, True
    # 5. Fail-open: a session left dead costs more than one bounded retry.
    return "crash", True
