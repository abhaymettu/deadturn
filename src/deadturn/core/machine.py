"""The session state machine: step(state, event, policy) -> (state, actions). Pure.

No clock, no randomness, no filesystem, no subprocess. Time is the event's `t`; jitter is a hash of the seed.
Every iteration over a map or set walks sorted keys, so a fold and a fold reloaded from its saved state emit the
same actions in the same order. DESIGN.md section 5 is the contract; the two tables below are that contract as data.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .canon import action_id, cut, dumps, unit
from .classify import classify
from .policy import SLOW, Policy

NEW, QUEUED, RUNNING, ENDED, WAITING = "NEW", "QUEUED", "RUNNING", "ENDED", "WAITING"
SUSPECT, BACKOFF, RECOVERING, ESCALATED, CLOSED = "SUSPECT", "BACKOFF", "RECOVERING", "ESCALATED", "CLOSED"
STATES = (NEW, QUEUED, RUNNING, ENDED, WAITING, SUSPECT, BACKOFF, RECOVERING, ESCALATED, CLOSED)
B_CLOSED, B_OPEN, B_HALF_OPEN = "CLOSED", "OPEN", "HALF_OPEN"
BREAKER_STATES = (B_CLOSED, B_OPEN, B_HALF_OPEN)

_ALL = frozenset(STATES)

# Lifecycle table (DESIGN 5): event kind -> the states in which its lifecycle row applies. Anywhere else the
# lifecycle state is unchanged. `step` consults this table before it runs a lifecycle handler.
LIFECYCLE: dict[str, frozenset[str]] = {
    "run_queued": _ALL - {ESCALATED, CLOSED},
    "turn_started": _ALL - {CLOSED},
    "turn_ended": _ALL - {CLOSED},  # in ESCALATED only for a run other than escalated_run
    "roll": frozenset({RUNNING, ENDED, SUSPECT}),
    "run_failed": _ALL - {CLOSED},  # vanished: RUNNING only
    "action_result": frozenset({RECOVERING}),
    "session_closed": _ALL,
}
# Timer rows of the lifecycle table: timer kind -> the states in which it may fire.
TIMER_STATES: dict[str, frozenset[str]] = {
    "backoff": frozenset({BACKOFF}),
    "stuck": _ALL - {RUNNING, ESCALATED, CLOSED},
    "recover": frozenset({RECOVERING}),
    "stall": frozenset({SUSPECT}),
    "wait_until": frozenset({WAITING}),
    "hung": frozenset({RUNNING}),
    "runaway": _ALL - {CLOSED},
    "orphan": frozenset({ENDED, WAITING, ESCALATED, CLOSED}),
    "refused_ttl": _ALL - {CLOSED},
}
TIMER_KINDS = ("backoff", "stuck", "recover", "stall", "wait_until", "hung", "runaway", "orphan", "refused_ttl")
_TIMER_RANK = {k: i for i, k in enumerate(TIMER_KINDS)}

# Orthogonal-events table (DESIGN 5): these kinds never change lifecycle state; each has one handler.
ORTHOGONAL: dict[str, str] = {
    "turn_refused": "refused (6.6)",
    "work_started": "work (7.1, 7.4)",
    "work_ended": "work (7.1, 7.4, 6.6)",
    "progress": "progress (7.3)",
    "proc_seen": "procs (7.5)",
    "proc_gone": "procs (7.5)",
    "probe_failed": "probe (7.1)",
    "parent_gone": "parent (7.5)",
    "tick": "timers only",
}
KINDS = tuple(sorted(set(LIFECYCLE) | set(ORTHOGONAL)))

LIVENESS_WKINDS = ("command", "subagent", "child", "timer")
ORPHAN_STATES = TIMER_STATES["orphan"]
RESEND_STATES = frozenset({NEW, ENDED, WAITING, SUSPECT})
MARKERS = ("done", "wait", "wait_until", "none")
# Schema enums and field types (section 3), checked by invalid() (C50a).
ENUMS = {"reason_refused": ("busy",), "source": ("output", "tool", "cpu"), "wkind": ("command", "subagent", "child", "timer"),
         "pstate": ("busy", "idle", "zombie"), "probe": ("work", "proc")}
STRINGS = ("run", "ref", "work", "action", "start", "cmd")
MAX_T = 2.0 ** 53  # beyond this an integer time has no exact float (C5a)
BOOLS = ("ok", "oom", "vanished")

# Required fields per kind (beyond v, eid, t, kind, and session for everything but tick).
REQUIRED: dict[str, tuple[str, ...]] = {
    "turn_started": ("run",), "turn_ended": ("run", "marker"), "run_failed": (), "run_queued": ("run",),
    "turn_refused": ("ref",), "roll": ("run",), "progress": ("source",), "work_started": ("work", "wkind"),
    "work_ended": ("work",), "proc_seen": ("pid", "start", "pstate"), "proc_gone": ("pid", "start"), "parent_gone": (),
    "session_closed": (), "action_result": ("action", "ok"), "probe_failed": ("probe",), "tick": (),
}


def invalid(ev: Any) -> str | None:
    """Why an event cannot be folded, or None. Unknown kinds and versions are reported here too."""
    if not isinstance(ev, dict):
        return "not an object"
    for k in ("v", "eid", "t", "kind"):
        if k not in ev:
            return f"missing {k}"
    if isinstance(ev["v"], bool) or ev["v"] != 1:
        return "unknown version"
    if not isinstance(ev["kind"], str) or ev["kind"] not in REQUIRED:
        return "unknown kind"
    if not isinstance(ev["eid"], str) or isinstance(ev["t"], bool) or not isinstance(ev["t"], (int, float)):
        return "bad eid or t"
    if ev["t"] != ev["t"] or ev["t"] in (float("inf"), float("-inf")) or abs(ev["t"]) > MAX_T:
        return "bad t"
    try:
        dumps(ev).encode("utf-8")
    except (UnicodeEncodeError, ValueError, TypeError, RecursionError):
        return "unencodable value"  # a lone surrogate at any depth, or nesting past the stack: never logged
    if ev["kind"] != "tick" and not isinstance(ev.get("session"), str):
        return "missing session"
    for k in REQUIRED[ev["kind"]]:
        if k not in ev:
            return f"missing {k}"
    for k in STRINGS:
        if k in ev and not isinstance(ev[k], str):
            return f"{k} must be a string"
    for k in BOOLS:
        if k in ev and not isinstance(ev[k], bool):
            return f"{k} must be true or false"
    for k, allowed in ENUMS.items():
        if k in ev and ev[k] not in allowed:
            return f"bad {k}"
    if "pid" in ev and (isinstance(ev["pid"], bool) or not isinstance(ev["pid"], int)):
        return "pid must be an integer"
    if "exit" in ev and (isinstance(ev["exit"], bool) or not isinstance(ev["exit"], int)):
        return "exit must be an integer"
    if "signal" in ev and (isinstance(ev["signal"], bool) or not isinstance(ev["signal"], (int, str))):
        return "signal must be an integer or a name"
    if ev["kind"] == "turn_refused" and ev.get("reason", "busy") not in ENUMS["reason_refused"]:
        return "bad reason"
    if ev["kind"] == "work_started" and ev.get("wkind") == "timer" and "due" not in ev:
        return "timer work without due"
    if ev["kind"] == "turn_ended":
        if ev["marker"] not in MARKERS:
            return "bad marker"
        if ev["marker"] == "wait_until" and "due" not in ev:
            return "wait_until without due"
    if "due" in ev:
        due = ev["due"]
        if isinstance(due, bool) or not isinstance(due, (int, float)) or due != due or due in (float("inf"),
                                                                                              float("-inf")) \
                or abs(due) > MAX_T:
            return "bad due"  # C5a: a NaN due would stall every timer
    if ev["kind"] == "run_failed" and "run" not in ev and not ev.get("vanished"):
        return "missing run"
    return None


@dataclass
class Breaker:
    state: str = B_CLOSED
    attempts: list[float] = field(default_factory=list)
    opened_at: float | None = None


@dataclass
class Pending:
    """A retry waiting in BACKOFF."""
    run: str
    cls: str
    error: str
    probe: bool
    due: float
    n: int


@dataclass
class Session:
    id: str
    state: str = NEW
    run: str | None = None  # run of the turn in flight, or of the last turn seen
    started_run: str | None = None  # the run whose turn_started was seen
    turn_start: float | None = None
    queued: list[Any] | None = None  # [run, t]
    left_running_at: float | None = None
    last_end: float | None = None
    last_progress: float | None = None
    w_empty_at: float | None = None
    escalated_run: str | None = None
    work: dict[str, dict[str, Any]] = field(default_factory=dict)  # W
    refused: dict[str, float] = field(default_factory=dict)  # R
    procs: dict[str, dict[str, Any]] = field(default_factory=dict)  # P, keyed "pid|start"
    breaker: Breaker = field(default_factory=Breaker)
    pending: Pending | None = None
    retries: int = 0  # retry emissions, for the retry id key
    recovery: list[str] = field(default_factory=list)  # action ids that put the session in RECOVERING
    auto_log: list[float] = field(default_factory=list)
    stall_reason: str | None = None
    stall_run: str | None = None
    probe_unknown: bool = False
    to: str = "parent"
    timers: dict[str, dict[str, float]] = field(default_factory=dict)
    emitted: list[str] = field(default_factory=list)
    seen: list[str] = field(default_factory=list)


@dataclass
class State:
    now: float | None = None
    sessions: dict[str, Session] = field(default_factory=dict)
    storm: list[float] = field(default_factory=list)  # retry emission times, all sessions, last 3,600 s
    skipped: int = 0
    # [start, end] after a policy edit: a timer due in [start, end) fires at end, when the log reaches it; one due
    # before start fires at its due (C46b). Set by the store on a refold, never by an event.
    hold: list[float] | None = None
    # Caches, never serialized: rebuilt by from_dict.
    _min_due: float | None = field(default=None, repr=False, compare=False)
    _seen: dict[str, set[str]] = field(default_factory=dict, repr=False, compare=False)
    _emitted: dict[str, set[str]] = field(default_factory=dict, repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        return {"now": self.now, "storm": list(self.storm), "skipped": self.skipped,
                "hold": None if self.hold is None else list(self.hold),
                "sessions": {sid: _session_dict(self.sessions[sid]) for sid in sorted(self.sessions)}}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "State":
        st = cls(now=d["now"], storm=list(d["storm"]), skipped=d["skipped"],
                 hold=None if d.get("hold") is None else list(d["hold"]))
        for sid in sorted(d["sessions"]):
            sd = dict(d["sessions"][sid])
            sd["breaker"] = Breaker(**sd["breaker"])
            sd["pending"] = Pending(**sd["pending"]) if sd["pending"] else None
            st.sessions[sid] = Session(**sd)
        st._index()
        return st

    def _index(self) -> None:
        self._seen = {sid: set(s.seen) for sid, s in self.sessions.items()}
        self._emitted = {sid: set(s.emitted) for sid, s in self.sessions.items()}
        dues = [due for s in self.sessions.values() for keys in s.timers.values() for due in keys.values()]
        self._min_due = min(dues) if dues else None


def _session_dict(s: Session) -> dict[str, Any]:
    d = {k: getattr(s, k) for k in Session.__dataclass_fields__}
    d["breaker"] = {"state": s.breaker.state, "attempts": list(s.breaker.attempts), "opened_at": s.breaker.opened_at}
    d["pending"] = None if s.pending is None else {k: getattr(s.pending, k) for k in Pending.__dataclass_fields__}
    d["work"] = {k: dict(s.work[k]) for k in sorted(s.work)}
    d["refused"] = {k: s.refused[k] for k in sorted(s.refused)}
    d["procs"] = {k: dict(s.procs[k]) for k in sorted(s.procs)}
    d["timers"] = {k: {kk: s.timers[k][kk] for kk in sorted(s.timers[k])} for k in sorted(s.timers) if s.timers[k]}
    d["queued"] = list(s.queued) if s.queued else None
    d["recovery"], d["auto_log"] = list(s.recovery), list(s.auto_log)
    d["emitted"], d["seen"] = list(s.emitted), list(s.seen)
    return d


class _Ctx:
    """One step's working set: the state, the policy and the actions emitted so far."""

    def __init__(self, st: State, p: Policy) -> None:
        self.st, self.p, self.out = st, p, []
        self.at: float | None = None  # while a timer fires: its due, so what it emits and arms counts from then

    @property
    def now(self) -> float:
        if self.at is not None:
            return self.at
        assert self.st.now is not None
        return self.st.now

    # ---- timers ----
    def set_timer(self, s: Session, kind: str, key: str, due: float) -> None:
        s.timers.setdefault(kind, {})[key] = due
        if self.st._min_due is None or due < self.st._min_due:
            self.st._min_due = due

    def clear_timer(self, s: Session, kind: str, key: str | None = None) -> None:
        if key is None:
            s.timers.pop(kind, None)
        elif kind in s.timers:
            s.timers[kind].pop(key, None)
            if not s.timers[kind]:
                del s.timers[kind]

    def has_timer(self, s: Session, kind: str, key: str | None = None) -> bool:
        return bool(s.timers.get(kind)) if key is None else key in s.timers.get(kind, {})

    # ---- actions ----
    def emit(self, s: Session, type_: str, kind: str, key: str, detail: str, **fields: Any) -> str | None:
        aid = action_id(s.id, type_, key)
        emitted = self.st._emitted.setdefault(s.id, set())
        if aid in emitted:
            return None
        emitted.add(aid)
        s.emitted.append(aid)
        to = "session" if type_ in ("retry", "continue", "resend") else s.to
        act = {"id": aid, "type": type_, "session": s.id, "t": self.now, "to": to, "kind": kind,
               "detail": cut(detail)}
        act.update(fields)
        self.out.append(act)
        return aid

    def notify(self, s: Session, kind: str, key: str, level: str, detail: str, to: str | None = None,
               **fields: Any) -> str | None:
        aid = self.emit(s, "notify", kind, f"{kind}|{key}" if key != "" else kind, detail, level=level, **fields)
        if aid is not None and to is not None:
            self.out[-1]["to"] = to
        return aid


def _busy_note(s: Session) -> str:
    busy = [s.procs[k] for k in sorted(s.procs) if s.procs[k].get("pstate") == "busy"]
    if not busy:
        return ""
    names = ", ".join(f"{b.get('pid')} {b.get('cmd', '')}".strip() for b in busy)
    return f"; a process is still running in the workdir: {names}"


def _alive(s: Session) -> bool:
    return any(w.get("wkind") in LIVENESS_WKINDS for w in s.work.values())


# ---------------------------------------------------------------- transitions

def _leave_running(c: _Ctx, s: Session) -> None:
    if s.state == RUNNING:
        s.left_running_at = c.now
        s.last_end = c.now
        c.clear_timer(s, "hung")


def _set_state(c: _Ctx, s: Session, new: str) -> None:
    if s.state == RUNNING and new != RUNNING:
        _leave_running(c, s)
    s.state = new


def _escalate(c: _Ctx, s: Session, run: str | None) -> None:
    _set_state(c, s, ESCALATED)
    s.escalated_run = run
    s.queued = None
    s.pending = None
    s.recovery = []
    for k in ("backoff", "stuck", "recover", "stall", "wait_until"):
        c.clear_timer(s, k)


def _recover(c: _Ctx, s: Session, ids: list[str], run: str | None) -> None:
    _set_state(c, s, RECOVERING)
    s.recovery = sorted(ids)
    c.clear_timer(s, "recover")
    c.set_timer(s, "recover", run or "", c.now + c.p.recover_s)


def _arm_stuck(c: _Ctx, s: Session) -> None:
    if s.queued is None or s.state not in TIMER_STATES["stuck"] or s.work:
        return
    if c.has_timer(s, "stuck"):
        return
    base = max(x for x in (s.queued[1], s.left_running_at, s.w_empty_at) if x is not None)
    c.set_timer(s, "stuck", str(s.queued[0]), base + c.p.stuck_s)


def _arm_hung(c: _Ctx, s: Session) -> None:
    if s.state != RUNNING or s.work:
        c.clear_timer(s, "hung")
        return
    base = max(x for x in (s.turn_start, s.last_progress, s.w_empty_at, c.now) if x is not None) \
        if s.turn_start is None else max(x for x in (s.turn_start, s.last_progress, s.w_empty_at) if x is not None)
    c.clear_timer(s, "hung")
    c.set_timer(s, "hung", s.run or "", base + c.p.silent_s)


def _sync_orphans(c: _Ctx, s: Session) -> None:
    if s.state not in ORPHAN_STATES:
        c.clear_timer(s, "orphan")
        return
    for key in sorted(s.procs):
        if c.has_timer(s, "orphan", key):
            continue
        if action_id(s.id, "notify", f"orphan|{key}") in c.st._emitted.get(s.id, ()):
            continue
        first = s.procs[key]["first"]
        base = max(first, s.last_end) if s.last_end is not None else first
        c.set_timer(s, "orphan", key, base + c.p.orphan_grace_s)


def _breaker_success(s: Session) -> None:
    b = s.breaker
    b.state, b.attempts, b.opened_at = B_CLOSED, [], None


def _resend_check(c: _Ctx, s: Session) -> list[str]:
    if s.work or s.state not in RESEND_STATES:
        return []
    ids = []
    for ref in sorted(s.refused):
        aid = c.emit(s, "resend", "resend", ref, f"resend refused message {ref}", ref=ref)
        del s.refused[ref]
        c.clear_timer(s, "refused_ttl", ref)
        if aid is not None:
            ids.append(aid)
    return ids


def _resend_recover(c: _Ctx, s: Session) -> None:
    """Run the resend check; a resend is a recovery action like a retry: RECOVERING with its deadline, and a
    failed delivery goes to a human (C32)."""
    ids = _resend_check(c, s)
    if ids:
        _recover(c, s, ids, s.run)


def _enter_suspect(c: _Ctx, s: Session, reason: str, run: str | None, delay: float | None) -> list[str]:
    """Transition into SUSPECT; returns the resend ids the 6.6 check emitted."""
    _set_state(c, s, SUSPECT)
    s.stall_reason, s.stall_run = reason, run
    c.clear_timer(s, "stall")
    if delay is not None:
        c.set_timer(s, "stall", run or "", c.now + delay)
    return _resend_check(c, s)


def _suspect_recover(c: _Ctx, s: Session, reason: str, run: str | None, delay: float) -> None:
    """Enter SUSPECT; a resend the check emits makes it a recovery (RECOVERING, C32) instead of a stall wait."""
    ids = _enter_suspect(c, s, reason, run, delay)
    if ids:
        c.clear_timer(s, "stall")
        _recover(c, s, ids, run)


def _stall_due(c: _Ctx, s: Session) -> None:
    """DESIGN 7.1: the SUSPECT timer came due (or a wait_until with no resend)."""
    if _alive(s):
        return  # alive and waiting on work; re-armed when W empties
    note = _busy_note(s)
    run = s.stall_run or ""
    if s.probe_unknown:
        c.notify(s, "stall_unverified", run, "info", f"session {s.id} looks stalled ({s.stall_reason}) but liveness "
                 f"could not be read{note}")
        _escalate(c, s, s.stall_run)
        return
    hour = [x for x in s.auto_log if c.now - x < 3600.0]
    s.auto_log = hour
    if (not hour or c.now - max(hour) >= c.p.auto_reset_s) and len(hour) < c.p.auto_per_hour:
        reason = s.stall_reason or "idle"
        aid = c.emit(s, "continue", "continue", f"{reason}|{run}", f"continue after {reason} stall{note}",
                     reason=reason, run=run)
        if aid is not None:
            s.auto_log.append(c.now)
            _recover(c, s, [aid], s.stall_run)
            return
    c.notify(s, "stall", run, "act", f"session {s.id} stalled ({s.stall_reason}); auto-continue budget spent{note}")
    _escalate(c, s, s.stall_run)


def _death(c: _Ctx, s: Session, run: str, cls: str, retryable: bool, error: str) -> None:
    """DESIGN 6: a death in any state but CLOSED and ESCALATED."""
    s.started_run, s.turn_start = None, None  # a late turn_ended for the dead run is never healthy (C17)
    if not retryable:
        c.notify(s, "fail_closed", run, "act", f"{cls}: {error[:300]}")
        _escalate(c, s, run)
        return
    if s.state == BACKOFF and s.pending is not None:
        # A newer death replaces the pending retry's cause and keeps its due (C25).
        s.pending.run, s.pending.cls, s.pending.error = run, cls, error
        c.clear_timer(s, "backoff")
        c.set_timer(s, "backoff", run, s.pending.due)
        return
    b = s.breaker
    b.attempts = [a for a in b.attempts if c.now - a < c.p.window_s]
    probe = False
    if b.state == B_CLOSED:
        if len(b.attempts) >= c.p.max_retries:
            b.state, b.opened_at = B_OPEN, c.now
            n = len(b.attempts)
            c.notify(s, "breaker_open", run, "act", f"{cls} death after {n} retr{'y' if n == 1 else 'ies'} in "
                     f"{int(c.p.window_s)} s: breaker open. {error[:200]}")
            _escalate(c, s, run)
            return
    elif b.state == B_OPEN:
        if b.opened_at is not None and c.now - b.opened_at < c.p.cooldown_s:
            c.notify(s, "breaker_open", run, "act", f"{cls} death while the breaker is open. {error[:200]}")
            _escalate(c, s, run)
            return
        probe = True
    else:  # HALF_OPEN: the probe died
        b.state, b.opened_at = B_OPEN, c.now
        c.notify(s, "breaker_open", run, "act", f"{cls} death after the probe retry: breaker reopened. {error[:200]}")
        _escalate(c, s, run)
        return
    n = len(b.attempts) + 1
    steps = c.p.slow_steps if cls in SLOW else c.p.fast_steps
    delay = steps[min(n, len(steps)) - 1] * (1 + c.p.jitter * unit(c.p.seed, s.id, run, n))
    s.pending = Pending(run=run, cls=cls, error=error, probe=probe, due=c.now + delay, n=n)
    _set_state(c, s, BACKOFF)
    c.clear_timer(s, "backoff")
    c.set_timer(s, "backoff", run, s.pending.due)


def _work_end(c: _Ctx, s: Session, wid: str) -> None:
    now = c.now
    removed = s.work.pop(wid, None) is not None
    c.clear_timer(s, "runaway", wid)
    if removed and not s.work:
        s.w_empty_at = now
        if s.state == SUSPECT:  # the stall delay restarts when W empties (C34)
            c.clear_timer(s, "stall")
            c.set_timer(s, "stall", s.stall_run or "", now + c.p.idle_s)
        c.clear_timer(s, "stuck")  # and so does the stuck delay (C30, DESIGN 14.1)
        _arm_stuck(c, s)
        _arm_hung(c, s)
    _resend_recover(c, s)


# ---------------------------------------------------------------- timers

def _fire(c: _Ctx, s: Session, kind: str, key: str) -> None:
    if s.state not in TIMER_STATES[kind]:
        return
    if kind == "backoff":
        pd = s.pending
        if pd is None:
            return
        c.st.storm = [x for x in c.st.storm if c.now - x < 3600.0]
        if len(c.st.storm) >= c.p.storm_per_hour:
            c.notify(s, "storm", pd.run, "act", f"{pd.cls} retry held: {len(c.st.storm)} retries in the last "
                     f"hour across sessions. {pd.error[:200]}")
            _escalate(c, s, pd.run)
            return
        s.retries += 1
        aid = c.emit(s, "retry", "retry", f"{pd.run}|{s.retries}", f"retry after {pd.cls}: {pd.error[:200]}",
                     run=pd.run, attempt=s.retries, cls=pd.cls, max=c.p.max_retries)
        s.breaker.attempts.append(c.now)
        if pd.probe and s.breaker.state == B_OPEN:
            s.breaker.state = B_HALF_OPEN
        c.st.storm.append(c.now)
        s.pending = None
        _recover(c, s, [aid] if aid else [], pd.run)
    elif kind == "stuck":
        if s.queued is None or s.work:
            return
        run = str(s.queued[0])
        s.queued = None  # C30b: one stuck death per queued message
        _death(c, s, run, "stuck", True, f"queued run {run} never started")
    elif kind == "recover":
        key_ids = sorted(s.recovery)
        rec = key_ids[0] if key_ids else key
        about = {"action": key_ids[0]} if key_ids else {}  # delivery holds it back if that action never ran (C46b)
        c.notify(s, "no_restart", rec, "act", f"no new turn within {int(c.p.recover_s)} s of the recovery action",
                 **about)
        _escalate(c, s, s.run)
    elif kind == "stall":
        _stall_due(c, s)
    elif kind == "wait_until":
        ids = _enter_suspect(c, s, "wait_until", key or s.run, None)
        if ids:
            _recover(c, s, ids, s.stall_run)
        else:
            _stall_due(c, s)
    elif kind == "hung":
        if s.work:
            return
        c.notify(s, "hung", s.run or "", "act", f"turn {s.run} silent for {int(c.p.silent_s)} s with no awaited "
                 "work; not retried, the process is still there")
    elif kind == "runaway":
        w = s.work.get(key)
        if w is not None and w.get("wkind") == "timer":
            _work_end(c, s, key)  # a scheduled wake past its due no longer holds the session alive
            return
        if w is None or w.get("wkind") != "command":
            return
        age = int(c.now - w["start"])
        c.notify(s, "runaway", key, "act", f"awaited command running {age} s: {w.get('label', '')}")
    elif kind == "orphan":
        p = s.procs.get(key)
        if p is None:
            return
        level = "info" if p.get("pstate") == "idle" else "act"
        c.notify(s, "orphan", key, level, f"orphan process {p['pid']} ({p.get('pstate')}) in the workdir after the "
                 f"turn ended: {p.get('cmd', '')}")
    elif kind == "refused_ttl":
        if key in s.refused:
            del s.refused[key]
            c.notify(s, "refused_expired", key, "info", f"refused message {key} never resent; dropped after "
                     f"{int(c.p.refused_ttl_s)} s")


def _fire_due(c: _Ctx, floor: float | None, sid_now: str | None = None) -> None:
    """Fire every timer due by now, earliest first. During a policy-edit refold (`st.hold`), a timer due before
    the hold fires only at an event of its own session, which shows the session went on past it (history); with
    none it waits for the edit and fires there. A tick or another session's event never decides it, so the
    action set does not depend on the scan cadence (C6a, C46b)."""
    st = c.st
    end = c.now
    while st._min_due is not None and st._min_due <= end:
        best: tuple[float, str, int, str] | None = None
        low: float | None = None
        for sid in sorted(st.sessions):
            s = st.sessions[sid]
            for kind in sorted(s.timers, key=_TIMER_RANK.__getitem__):
                for key in sorted(s.timers[kind]):
                    due = s.timers[kind][key]
                    if low is None or due < low:
                        low = due
                    if due <= end and (st.hold is None or (due < st.hold[0] and sid == sid_now)):
                        cand = (due, sid, _TIMER_RANK[kind], key)
                        if best is None or cand < best:
                            best = cand
        if best is None:
            st._min_due = low
            return
        due, sid, rank, key = best
        s = st.sessions[sid]
        kind = TIMER_KINDS[rank]
        c.clear_timer(s, kind, key)
        c.at = due if floor is None else max(due, floor)  # at its due, never before the previous event
        floor = c.at  # a timer this one arms in the past fires at this time, whatever the tick cadence
        try:
            _fire(c, s, kind, key)
            _sync_orphans(c, s)
        finally:
            c.at = None


# ---------------------------------------------------------------- events

def _lifecycle(c: _Ctx, s: Session, ev: dict[str, Any]) -> None:
    kind, now = ev["kind"], c.now
    if kind == "run_queued":
        s.queued = [ev["run"], now]
        if s.state != RUNNING:
            _set_state(c, s, QUEUED)
            c.clear_timer(s, "stuck")
            c.clear_timer(s, "recover")
            c.clear_timer(s, "backoff")
            s.pending = None
            s.recovery = []
    elif kind == "turn_started":
        _set_state(c, s, RUNNING)
        s.run = s.started_run = ev["run"]
        s.turn_start = s.last_progress = now
        s.queued = None
        s.pending = None
        s.recovery = []
        s.escalated_run = None
        for k in ("backoff", "stuck", "recover", "stall", "wait_until"):
            c.clear_timer(s, k)
        _arm_hung(c, s)
    elif kind == "turn_ended":
        run = ev["run"]
        if s.queued is not None and s.queued[0] == run and s.started_run != run:
            # C30c: the queued run ended without starting: withdrawn. No turn ended; a live turn or a pending
            # retry is untouched. A session that was only queued now waits on its human.
            s.queued = None
            c.clear_timer(s, "stuck")
            if s.state == QUEUED:
                _set_state(c, s, WAITING)
                _resend_recover(c, s)
            return
        if s.state == ESCALATED and run == s.escalated_run:
            return
        if s.state == RUNNING and s.started_run is not None and run != s.started_run:
            return  # C30c: not the live turn's end (a run withdrawn behind it, past the queue slot, or a stale end)
        healthy = s.started_run == run and s.turn_start is not None and now - s.turn_start >= c.p.healthy_s
        if s.state == RUNNING:
            _leave_running(c, s)
        s.last_end = now
        if healthy:
            _breaker_success(s)
        s.run = run
        s.started_run = None
        s.turn_start = None
        s.pending = None
        s.recovery = []
        s.escalated_run = None
        s.probe_unknown = False
        for k in ("backoff", "stuck", "recover", "stall", "wait_until", "hung", "orphan"):
            c.clear_timer(s, k)  # orphan: re-armed from this turn end by _sync_orphans (C43)
        marker = ev["marker"]
        if marker == "done":
            _set_state(c, s, ENDED)
            _resend_recover(c, s)
        elif marker == "wait":
            _set_state(c, s, WAITING)
            _resend_recover(c, s)
        elif marker == "wait_until":
            _set_state(c, s, WAITING)
            c.set_timer(s, "wait_until", run, float(ev["due"]))
            _resend_recover(c, s)
        else:
            _suspect_recover(c, s, "idle", run, c.p.idle_s)
    elif kind == "roll":
        if s.state == RUNNING:
            _leave_running(c, s)
        s.probe_unknown = False
        s.run = ev["run"]
        _suspect_recover(c, s, "roll", ev["run"], c.p.roll_s)
    elif kind == "run_failed":
        vanished = bool(ev.get("vanished"))
        if vanished and s.state != RUNNING:
            return
        run = ev.get("run") or s.run or ""
        if s.queued is not None and s.queued[0] == run:
            s.queued = None  # C30c: the queued run failed; one death, not a second stuck one
        error = str(ev.get("error") or ("process vanished" if vanished else ""))
        cls, retryable = classify(error, ev.get("exit"), ev.get("signal"), ev.get("oom"), c.p)
        if s.state == ESCALATED:
            if not retryable and not vanished:
                c.notify(s, "fail_closed", run, "act", f"{cls}: {error[:300]}")
            return
        if s.state == RUNNING:
            _leave_running(c, s)
        _death(c, s, run, cls, retryable, error)
    elif kind == "action_result":
        if not ev["ok"] and ev["action"] in s.recovery:
            c.notify(s, "retry_undelivered", sorted(s.recovery)[0], "act",
                     f"recovery action {ev['action']} was not delivered: {str(ev.get('note', ''))[:200]}")
            _escalate(c, s, s.run)
    elif kind == "session_closed":
        _set_state(c, s, CLOSED)
        s.refused, s.work, s.queued, s.pending, s.recovery = {}, {}, None, None, []
        for k in TIMER_KINDS:
            if k != "orphan":
                c.clear_timer(s, k)


def _orthogonal(c: _Ctx, s: Session, ev: dict[str, Any]) -> None:
    kind, now = ev["kind"], c.now
    if kind == "turn_refused":
        ref = str(ev["ref"])
        if action_id(s.id, "resend", ref) in c.st._emitted.get(s.id, ()):
            # refused again after its one resend (C32): a human decides, never a second resend
            c.notify(s, "refused_expired", ref, "act", f"message {ref} refused again after its resend; not resent")
        elif ref not in s.refused:
            s.refused[ref] = now
            c.set_timer(s, "refused_ttl", ref, now + c.p.refused_ttl_s)
    elif kind == "work_started":
        wid = str(ev["work"])
        s.work[wid] = {"wkind": ev["wkind"], "start": now, "label": str(ev.get("label", ""))}
        if ev["wkind"] == "command":
            c.set_timer(s, "runaway", wid, now + c.p.runaway_s)
        elif ev["wkind"] == "timer":
            c.set_timer(s, "runaway", wid, float(ev["due"]))  # it leaves W at its due (C34)
        c.clear_timer(s, "hung")
    elif kind == "work_ended":
        _work_end(c, s, str(ev["work"]))
    elif kind == "progress":
        s.last_progress = now
        if s.state == RUNNING:
            _arm_hung(c, s)
    elif kind == "probe_failed":
        if ev["probe"] == "work":
            s.probe_unknown = True
    elif kind == "proc_seen":
        key = f"{ev['pid']}|{ev['start']}"
        old = s.procs.get(key)
        s.procs[key] = {"pid": ev["pid"], "start": ev["start"], "cmd": cut(str(ev.get("cmd", "")), 200),
                        "pstate": ev.get("pstate", "idle"), "first": old["first"] if old else now}
    elif kind == "proc_gone":
        key = f"{ev['pid']}|{ev['start']}"
        s.procs.pop(key, None)
        c.clear_timer(s, "orphan", key)
    elif kind == "parent_gone":
        s.to = "fallback"
        c.notify(s, "parent_gone", "", "info", f"supervisor gone ({ev.get('reason', '')}); reports go to the fallback",
                 to="fallback")


def step(st: State, ev: dict[str, Any], p: Policy | None = None) -> tuple[State, list[dict[str, Any]]]:
    """Fold one event into the state (in place) and return it with the actions it emitted."""
    p = p or Policy()
    c = _Ctx(st, p)
    if invalid(ev) is not None:
        st.skipped += 1
        return st, c.out
    kind = ev["kind"]
    sid: str = ev.get("session") or ""
    if kind != "tick":
        s0 = st.sessions.get(sid)
        if s0 is not None and ev["eid"] in st._seen.get(sid, ()):
            return st, c.out  # C4: a duplicate eid is a no-op
    t, floor = float(ev["t"]), st.now
    if st.now is None or t > st.now:
        st.now = t
    if st.hold is not None and st.now >= st.hold[1]:  # the log reached the edit: held timers fire at it (C46b)
        floor = st.hold[1] if floor is None else max(floor, st.hold[1])
        st.hold = None
    _fire_due(c, floor, None if kind == "tick" else sid)
    if kind == "tick":
        return st, c.out
    s = st.sessions.get(sid)
    if s is None:
        s = st.sessions[sid] = Session(id=sid)
    if s.state == CLOSED and kind not in ("proc_seen", "proc_gone"):
        return st, c.out
    st._seen.setdefault(sid, set()).add(ev["eid"])
    s.seen.append(ev["eid"])
    if kind in LIFECYCLE:
        if s.state in LIFECYCLE[kind]:
            _lifecycle(c, s, ev)
            _arm_stuck(c, s)
    else:
        _orthogonal(c, s, ev)
    _sync_orphans(c, s)
    return st, c.out


def fold(events: Any, p: Policy | None = None, st: State | None = None) -> tuple[State, list[dict[str, Any]]]:
    """Fold an iterable of events. Returns the final state and every action, in emission order."""
    p = p or Policy()
    st = st if st is not None else State()
    out: list[dict[str, Any]] = []
    for ev in events:
        _, acts = step(st, ev, p)
        out.extend(acts)
    return st, out
