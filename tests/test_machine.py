"""Fold mechanics: C3 to C7, C6a, C6b."""

import json
import random

from helpers import P, Run, ended, ev, failed, started, tick, ticks

from deadturn.core import (BREAKER_STATES, KINDS, LIFECYCLE, ORTHOGONAL, STATES, State, action_id, dumps, fold,
                           step)
from deadturn.core.machine import TIMER_KINDS


def _reload(st):
    return State.from_dict(json.loads(json.dumps(st.to_dict())))


def test_C4_duplicate_eid_is_a_no_op():
    st = State()
    step(st, started(0, "r1", eid="a"))
    step(st, failed(10, "r1", eid="b"))
    snap = dumps(st.to_dict())
    _, acts = step(st, failed(50, "r1", "401 unauthorized", eid="b"))
    assert acts == [] and dumps(st.to_dict()) == snap
    _, acts = step(st, started(60, "r9", eid="a"))
    assert acts == [] and dumps(st.to_dict()) == snap


def test_C5_now_never_goes_backwards():
    st = State()
    step(st, started(100, "r1"))
    step(st, ended(50, "r1"))
    assert st.now == 100
    step(st, tick(10))
    assert st.now == 100


# One reachable prelude per lifecycle state.
PRELUDES = {
    "NEW": [],
    "QUEUED": [ev("run_queued", 0, run="q")],
    "RUNNING": [started(0, "r1")],
    "ENDED": [started(0, "r1"), ended(1, "r1")],
    "WAITING": [started(0, "r1"), ended(1, "r1", "wait")],
    "SUSPECT": [started(0, "r1"), ended(1, "r1", "none")],
    "BACKOFF": [started(0, "r1"), failed(1, "r1")],
    "RECOVERING": [started(0, "r1"), failed(1, "r1"), tick(40)],
    "ESCALATED": [started(0, "r1"), failed(1, "r1", "401 unauthorized")],
    "CLOSED": [started(0, "r1"), ev("session_closed", 1, reason="x")],
}


def _probe(kind, t):
    f = {"turn_started": {"run": "r2"}, "turn_ended": {"run": "r2", "marker": "done"}, "roll": {"run": "r2"},
         "run_failed": {"run": "r2", "error": "boom"}, "run_queued": {"run": "q2"},
         "turn_refused": {"ref": "m", "reason": "busy"}, "progress": {"source": "tool"},
         "work_started": {"work": "w", "wkind": "command", "label": "x"}, "work_ended": {"work": "w"},
         "proc_seen": {"pid": 9, "start": "1", "cmd": "x", "pstate": "busy"}, "proc_gone": {"pid": 9, "start": "1"},
         "parent_gone": {"reason": "x"}, "session_closed": {"reason": "x"}, "action_result": {"action": "zz",
                                                                                             "ok": False},
         "probe_failed": {"probe": "work"}, "tick": {}}[kind]
    return ev(kind, t, None if kind == "tick" else "s", **f)


def test_C6_every_state_event_pair_against_both_tables():
    assert set(KINDS) == set(LIFECYCLE) | set(ORTHOGONAL) and not set(LIFECYCLE) & set(ORTHOGONAL)
    assert len(STATES) == 10
    for state, prelude in PRELUDES.items():
        for kind in KINDS:
            st, _ = fold([dict(e) for e in prelude])
            s = st.sessions.get("s")
            assert (s.state if s else "NEW") == state
            before = dumps(st.to_dict())
            _, acts = step(st, _probe(kind, 2))
            after = st.sessions["s"].state if "s" in st.sessions else "NEW"
            if kind not in LIFECYCLE or state not in LIFECYCLE[kind]:
                assert after == state, (state, kind, after)
            if state == "CLOSED" and kind not in ("proc_seen", "proc_gone", "tick"):
                assert dumps(st.to_dict()).replace('"now":2.0', '"now":1.0') == before, kind
                assert acts == []
            if kind in ORTHOGONAL:
                # orthogonal handlers emit only their own kinds
                allowed = {"parent_gone": {"parent_gone"}, "work_ended": {"resend"}}.get(kind, set())
                assert {a["kind"] for a in acts} <= allowed, (state, kind, acts)


def test_C6a_timer_order_is_due_session_kind_key():
    # two sessions with equal due fire in session order
    evs = [ended(0, "r", "none", s="b"), ended(0, "r", "none", s="a"), tick(1000)]
    _, acts = fold(evs)
    assert [a["session"] for a in acts] == ["a", "b"]
    # two timers of one session with equal due: timer_kind order (runaway before orphan), then key
    evs = [started(0, "r1"), ev("work_started", 0, work="wz", wkind="command"),
           ev("work_started", 0, work="wa", wkind="command"), tick(2700)]
    _, acts = fold(evs)
    assert [a["kind"] for a in acts] == ["runaway", "runaway"]
    assert acts[0]["id"] == action_id("s", "notify", "runaway|wa")
    assert acts[1]["id"] == action_id("s", "notify", "runaway|wz")
    # timer kinds of one session with equal due fire in timer_kind order: wait_until (moving to SUSPECT, which
    # clears the orphan timer) before orphan
    evs = [ended(10, "r1", "wait_until", due=80.0), ev("proc_seen", 20, pid=7, start="1", pstate="idle"), tick(80)]
    _, acts = fold(evs)
    assert [a["type"] for a in acts] == ["continue"]
    # an event at t never sees a timer due before t unfired: the retry fires before the turn_started that
    # would have cancelled it
    st = State()
    for e in (started(0, "r1"), failed(1, "r1")):
        step(st, e)
    due = st.sessions["s"].pending.due
    _, acts = step(st, started(due + 5, "r2"))
    assert [a["type"] for a in acts] == ["retry"]
    # equal-due orphan timers: reload between them emits the same order as one pass
    evs = [started(0, "r1"), ended(10, "r1"), ev("proc_seen", 20, pid=2, start="5", pstate="busy"),
           ev("proc_seen", 20, pid=1, start="9", pstate="idle"), tick(80)]
    _, one = fold(evs)
    st, a1 = fold(evs[:4])
    st, a2 = fold(evs[4:], st=_reload(st))
    assert [a["id"] for a in one] == [a["id"] for a in a1 + a2] and len(one) == 2


def test_C6b_ids_follow_the_key_table_and_never_collide():
    r = Run()
    r(started(0, "r1"), failed(10, "r1"), ticks(11, 200, 5))
    a = r.of("retry")[0]
    assert a["id"] == action_id("s", "retry", "r1|1")
    # two no_restart alerts after two separate resend recoveries
    r = Run()
    r(started(0, "r1"), ended(10, "r1", "wait_until", due=100), ev("turn_refused", 20, ref="m1", reason="busy"),
      ticks(21, 800, 10))
    r(ended(810, "r2", "wait_until", due=900), ev("turn_refused", 820, ref="m2", reason="busy"), ticks(821, 1600, 10))
    nr = r.of("notify", "no_restart")
    resends = r.of("resend")
    assert len(nr) == 2 and len(resends) == 2 and nr[0]["id"] != nr[1]["id"]
    assert nr[0]["id"] == action_id("s", "notify", f"no_restart|{resends[0]['id']}")
    # one cause re-derived after a reload yields the same id
    evs = [started(0, "r1"), failed(10, "r1"), tick(5), tick(200)]
    _, x = fold(evs)
    st, _ = fold(evs[:2])
    _, y = fold(evs[2:], st=_reload(st))
    assert [a["id"] for a in x] == [a["id"] for a in y]


def _random_stream(rng, n):
    sessions = ["a", "b", "c"]
    runs = ["r1", "r2", "r3", "r4"]
    t, out = 0.0, []
    kinds = list(KINDS)
    for i in range(n):
        t += rng.choice([0, 1, 5, 30, 120, 400, 700, 2000])
        k = rng.choice(kinds)
        s = rng.choice(sessions)
        f = {"turn_started": {"run": rng.choice(runs)},
             "turn_ended": {"run": rng.choice(runs), "marker": rng.choice(["done", "wait", "wait_until", "none"]),
                            "due": t + rng.choice([0, 100, 1000])},
             "roll": {"run": rng.choice(runs)},
             "run_failed": rng.choice([{"run": rng.choice(runs), "error": rng.choice(["oom", "401", "429", "x"])},
                                       {"vanished": True, "error": "process vanished"}]),
             "run_queued": {"run": rng.choice(runs)}, "turn_refused": {"ref": rng.choice(["m1", "m2"]),
                                                                        "reason": "busy"},
             "progress": {"source": "cpu"}, "work_started": {"work": rng.choice(["w1", "w2"]),
                                                             "wkind": rng.choice(["command", "child"])},
             "work_ended": {"work": rng.choice(["w1", "w2"])},
             "proc_seen": {"pid": rng.choice([1, 2]), "start": "1", "pstate": rng.choice(["busy", "idle"])},
             "proc_gone": {"pid": rng.choice([1, 2]), "start": "1"}, "parent_gone": {"reason": "x"},
             "session_closed": {"reason": "x"}, "probe_failed": {"probe": rng.choice(["work", "proc"])},
             "action_result": {"action": "x", "ok": rng.choice([True, False])}, "tick": {}}[k]
        if k == "session_closed" and rng.random() < 0.8:
            k, f = "tick", {}
        out.append(ev(k, t, None if k == "tick" else s, eid=f"x{i}" if rng.random() < 0.9 else "x0", **f))
    return out


def test_C7_seeded_fuzz_never_leaves_the_declared_states():
    rng = random.Random(20261204)
    for _ in range(10_000):
        st = State()
        ids = set()
        for e in _random_stream(rng, 24):
            _, acts = step(st, e)
            for s in st.sessions.values():
                assert s.state in STATES and s.breaker.state in BREAKER_STATES
                assert set(s.timers) <= set(TIMER_KINDS)
            for a in acts:
                assert a["id"] not in ids
                ids.add(a["id"])
                assert len(a["detail"]) <= 400


def test_C3_chunked_fold_with_reload_equals_one_pass():
    rng = random.Random(7)
    for _ in range(200):
        evs = _random_stream(rng, 60)
        st1, a1 = fold([dict(e) for e in evs])
        cuts = sorted(rng.sample(range(1, len(evs)), 4))
        st, acts, prev = State(), [], 0
        for c in cuts + [len(evs)]:
            st, more = fold([dict(e) for e in evs[prev:c]], st=st)
            acts += more
            st = _reload(st)
            prev = c
        assert dumps(st.to_dict()) == dumps(st1.to_dict())
        assert [dumps(a) for a in acts] == [dumps(a) for a in a1]


def test_C5a_nonfinite_t_or_due_is_invalid_and_never_stalls_timers():
    from deadturn.core import invalid
    base = ended(10, "x", "wait_until", s="a", due=100.0)
    assert invalid(base) is None
    for bad in (float("nan"), float("inf"), float("-inf"), True, "100"):
        assert invalid(dict(base, due=bad)) is not None, bad
        assert invalid(ev("work_started", 0, work="w", wkind="timer", due=bad)) is not None, bad
    # a folded stream skips it, and another session's retry still fires
    _, acts = fold([dict(base, due=float("nan")), started(20, "r1", s="b"), failed(30, "r1", s="b"), tick(100)])
    assert [a["type"] for a in acts] == ["retry"]


def test_C6b_ids_never_collide_across_sessions_whose_names_contain_the_separator():
    assert action_id("x|retry", "notify", "fail_closed|1") != action_id("x", "retry", "notify|fail_closed|1")
    assert action_id("a", "b|c", "d") != action_id("a|b", "c", "d")
    evs = [ev("run_failed", 0, "x|retry", run="1", error="401 unauthorized"),
           started(1, "notify|fail_closed", s="x"), failed(2, "notify|fail_closed", s="x"), tick(30)]
    _, acts = fold(evs)
    assert sorted(a["type"] for a in acts) == ["notify", "retry"]
    assert len({a["id"] for a in acts}) == 2


def test_C50a_schema_enums_and_types_are_validated():
    from deadturn.core import invalid
    good = [ev("progress", 0, source="tool"), ev("work_started", 0, work="w", wkind="child"),
            ev("proc_seen", 0, pid=3, start="1", cmd="x", pstate="idle"), ev("probe_failed", 0, probe="work"),
            ev("action_result", 0, action="a", ok=False), failed(0, "r", oom=True)]
    assert [invalid(e) for e in good] == [None] * len(good)
    bad = [ev("progress", 0), ev("progress", 0, source="vibes"), ev("work_started", 0, work="w", wkind="job"),
           ev("proc_seen", 0, pid=3, start="1"), ev("proc_seen", 0, pid=3, start="1", pstate="running"),
           ev("proc_seen", 0, pid=True, start="1", pstate="idle"), ev("probe_failed", 0, probe="disk"),
           ev("action_result", 0, action="a", ok="yes"), failed(0, "r", oom="true"), started(0, 7),
           ev("work_ended", 0, work=["w"])]
    assert all(invalid(e) is not None for e in bad), [e for e in bad if invalid(e) is None]


def test_C5a_times_beyond_float_range_and_bad_unicode_are_invalid():
    from deadturn.core import invalid
    assert invalid(started(10 ** 400, "r1")) is not None
    assert invalid(ended(0, "r1", "wait_until", due=10 ** 400)) is not None
    assert invalid(started(0, "\ud800")) is not None
    assert invalid(ev("turn_ended", 0, "\udfff", run="r", marker="done")) is not None
    assert invalid(started(1_700_000_000, "r1")) is None


def test_C50a_more_schema_fields_are_validated():
    from deadturn.core import invalid
    assert invalid(ev("turn_refused", 0, ref="m", reason="busy")) is None
    for bad in (dict(started(0, "r"), v=True), ev("turn_refused", 0, ref="m", reason="nope"), failed(0, "r", exit="1"), failed(0, "r", signal=9.5),
                ev("work_started", 0, work="t", wkind="timer"), ev("proc_seen", 0, pid=1, start="1", pstate="idle", cmd=3)):
        assert invalid(bad) is not None, bad


def test_C5a_no_field_value_crashes_the_fold_and_a_bad_line_is_skipped():
    # every field of every kind, set to a value of the wrong shape, is either folded or skipped: never a crash
    from deadturn.core.machine import REQUIRED
    weird = ({}, [], [137], None, True, 1.5, -1, 10 ** 400, "x", float("nan"), {"m": "\ud83d"})
    fields = {"v", "eid", "t", "kind", "session", "run", "marker", "due", "ref", "reason", "source", "work", "wkind",
              "pid", "start", "pstate", "cmd", "action", "ok", "probe", "error", "exit", "signal", "oom", "vanished",
              "label", "note"}
    base = {"run": "r1", "marker": "done", "ref": "m1", "source": "tool", "work": "w1", "wkind": "command",
            "pid": 7, "start": "1", "pstate": "busy", "action": "a", "ok": False, "probe": "work"}
    for kind, req in REQUIRED.items():
        stream = []
        for i, (f, w) in enumerate((f, w) for f in sorted(fields) for w in weird):
            s = f"s{i}"
            good = ev(kind, 50, s, **{k: base[k] for k in req})
            stream += [started(0, "r1", s=s), ev("work_started", 1, s, work="w0", wkind="command"), dict(good, **{f: w})]
        st, acts = fold(stream + [tick(5000)])
        dumps(st.to_dict()).encode()
        for a in acts:
            dumps(a).encode()
    # a non-string kind is reported, not raised
    from deadturn.core import invalid
    assert invalid(dict(tick(0), kind={})) is not None
    assert invalid(failed(0, "r", error={"m": "\ud83d"})) is not None


def test_C6a_a_timer_fires_at_its_due_whatever_the_tick_cadence():
    # one late tick and a tick every second give the same actions, at the same times
    base = [started(0, "r1"), failed(10, "r1", "529 overloaded")]
    _, sparse = fold(base + [tick(5000)])
    _, dense = fold(base + ticks(11, 5000, 1.0))
    assert [a["type"] for a in sparse] == ["retry", "notify"]
    assert [dumps(a) for a in sparse] == [dumps(a) for a in dense]
    retry, gone = sparse
    assert 10 < retry["t"] < 100 and gone["kind"] == "no_restart" and gone["t"] == retry["t"] + 600
    # an orphan armed by a timer that escalates fires at that timer's time, whatever the cadence
    for tail in ([ended(2, "r1", "none")], [failed(2, "r1", "529 overloaded")]):
        base = [started(0, "r1"), ev("proc_seen", 1, pid=7, start="100", cmd="sleep 999", pstate="idle")] + tail
        _, sparse = fold(base + [tick(9000)])
        _, dense = fold(base + ticks(3, 9000, 1.0))
        assert [dumps(a) for a in sparse] == [dumps(a) for a in dense]
    # a timer set already past fires at the previous event's time, never before it
    _, acts = fold([started(0, "r1"), tick(50), ended(60, "r1", "wait_until", due=20.0), tick(70)])
    assert [(a["type"], a["t"]) for a in acts] == [("continue", 60.0)]
