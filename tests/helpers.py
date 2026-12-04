"""Event builders for claim tests. Every event gets a fresh eid unless one is given."""

from __future__ import annotations

import itertools
from dataclasses import replace
from typing import Any

from deadturn.core import Policy, State, fold, step

_n = itertools.count()


def ev(kind: str, t: float, session: str | None = "s", **f: Any) -> dict[str, Any]:
    e = {"v": 1, "eid": f.pop("eid", f"e{next(_n)}"), "t": t, "kind": kind}
    if session is not None and kind != "tick":
        e["session"] = session
    e.update(f)
    return e


def tick(t: float) -> dict[str, Any]:
    return ev("tick", t, None)


def ticks(t0: float, t1: float, every: float = 15.0) -> list[dict[str, Any]]:
    out, t = [], t0
    while t <= t1:
        out.append(tick(t))
        t += every
    return out


def started(t: float, run: str = "r1", s: str = "s", **f: Any) -> dict[str, Any]:
    return ev("turn_started", t, s, run=run, **f)


def ended(t: float, run: str = "r1", marker: str = "done", s: str = "s", **f: Any) -> dict[str, Any]:
    return ev("turn_ended", t, s, run=run, marker=marker, **f)


def failed(t: float, run: str = "r1", error: str = "out of memory", s: str = "s", **f: Any) -> dict[str, Any]:
    return ev("run_failed", t, s, run=run, error=error, **f)


def P(**kw: Any) -> Policy:
    return replace(Policy(), **kw)


class Run:
    """Fold events one at a time and keep the actions, so a test can check state between steps."""

    def __init__(self, policy: Policy | None = None) -> None:
        self.p = policy or Policy()
        self.st = State()
        self.acts: list[dict[str, Any]] = []

    def __call__(self, *events: Any) -> list[dict[str, Any]]:
        out = []
        for e in events:
            for x in (e if isinstance(e, list) else [e]):
                _, a = step(self.st, x, self.p)
                out.extend(a)
        self.acts.extend(out)
        return out

    def s(self, sid: str = "s") -> Any:
        return self.st.sessions[sid]

    def of(self, type_: str | None = None, kind: str | None = None, session: str | None = None) -> list[dict]:
        return [a for a in self.acts if (type_ is None or a["type"] == type_) and (kind is None or a["kind"] == kind)
                and (session is None or a["session"] == session)]


def fold_all(events: list[dict[str, Any]], p: Policy | None = None) -> tuple[State, list[dict[str, Any]]]:
    return fold(events, p)
