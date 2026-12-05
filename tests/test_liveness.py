"""Stuck, refused, stalls and liveness: C30 to C45."""

from helpers import P, Run, ended, ev, failed, started, tick, ticks

from deadturn.core import fold
from deadturn.markers import apply_markers


def test_C30_queued_never_started_is_a_stuck_death_fast_backoff():
    r = Run()
    r(ev("run_queued", 0, run="q1"), ticks(1, 299, 1))
    assert r.s().state == "QUEUED"
    r(tick(300))
    assert r.s().state == "BACKOFF" and r.s().pending.cls == "stuck"
    assert 15 <= r.s().pending.due - 300 <= 22.5
    r(ticks(301, 330, 1))
    assert r.of("retry")[0]["cls"] == "stuck"
    # queued behind a live turn: judged only stuck_s after that turn ends
    r = Run()
    r(started(0, "r1"), ev("run_queued", 10, run="q1"), ticks(11, 1000, 10), ended(1000, "r1"))
    assert r.s().state == "ENDED"
    r(ticks(1001, 1299, 1))
    assert r.s().pending is None
    r(tick(1300))
    assert r.s().state == "BACKOFF" and r.s().pending.cls == "stuck"


def test_C30b_stuck_timer_clears_queued_one_death_one_retry():
    r = Run()
    r(ev("run_queued", 0, run="q1"), tick(300))
    assert r.s().queued is None
    r([tick(301 + i * 15) for i in range(100)])
    assert len(r.of("retry")) == 1
    assert r.s().state in ("RECOVERING", "ESCALATED")


def test_C30c_queued_run_withdrawn_before_start_is_never_stuck():
    # a queued message cancelled before it starts: the adapter reports its end, which clears queued
    r = Run()
    r(ev("run_queued", 0, run="q1"), ended(5, "q1", "wait"), ticks(6, 2000, 10))
    assert r.s().queued is None and r.s().state == "WAITING"
    assert r.s().pending is None and not r.of("retry")
    # behind a live turn, withdrawn while that turn runs
    r = Run()
    r(started(0, "r1"), ev("run_queued", 10, run="q1"), ended(20, "q1", "wait"), ended(30, "r1"))
    r(ticks(31, 2000, 10))
    assert r.s().pending is None and not r.of("retry")
    # an end for another run keeps the queued message under watch (C30)
    r = Run()
    r(started(0, "r1"), ev("run_queued", 10, run="q1"), ended(30, "r1"), ticks(31, 400, 10))
    assert [a["cls"] for a in r.of("retry")] == ["stuck"]


def test_C30_stuck_waits_while_work_is_awaited_then_rearms():
    r = Run()
    r(ev("run_queued", 0, run="q1"), ev("work_started", 10, work="w", wkind="subagent"), ticks(11, 1000, 10))
    assert r.s().pending is None and not r.of("retry")
    r(ev("work_ended", 1000, work="w"), ticks(1001, 1299, 1))
    assert r.s().pending is None
    r(tick(1300))
    assert r.s().pending is not None and r.s().pending.cls == "stuck"


def test_C30c_a_failed_queued_run_is_one_death_not_two():
    r = Run()
    r(ev("run_queued", 0, run="q1"), failed(10, "q1"), ticks(11, 2000, 5))
    assert len(r.of("retry")) == 1 and r.s().queued is None


def test_C30a_turn_end_without_start_leaves_new_and_is_never_healthy():
    r = Run()
    r(ended(500, "r1"))
    assert r.s().state == "ENDED"
    r(started(600, "r2"), failed(610, "r2"), ticks(611, 700, 5))
    r(started(800, "r3"), failed(810, "r3"), ticks(811, 1000, 5))
    attempts = list(r.s().breaker.attempts)
    r(ended(5000 - 4000 + 500, "r9"))  # an end for a run never seen to start, long after: not healthy
    assert r.s().breaker.attempts == attempts


def test_C31_turn_refused_changes_neither_lifecycle_nor_breaker():
    for prelude in ([], [started(0, "r1")], [started(0, "r1"), ended(10, "r1")],
                    [started(0, "r1"), failed(10, "r1")]):
        r = Run()
        r(prelude)
        before = (r.s().state if prelude else "NEW", r.s().breaker.state if prelude else "CLOSED",
                  list(r.s().breaker.attempts) if prelude else [])
        r(ev("turn_refused", 11, ref="m1", reason="busy"))
        assert (r.s().state, r.s().breaker.state, r.s().breaker.attempts) == before


def test_C32_refused_resent_once_at_the_right_moment():
    # started, refused, ended done: resend at the turn end, not before
    r = Run()
    out = r(started(0, "r1"), ev("turn_refused", 5, ref="m1", reason="busy"))
    assert not [a for a in out if a["type"] == "resend"]
    out = r(ended(10, "r1"))
    assert [a["ref"] for a in out if a["type"] == "resend"] == ["m1"]
    r(ticks(11, 30000, 600), ev("work_ended", 30001, work="x"), ended(30002, "r1"))
    assert len(r.of("resend")) == 1
    # a refusal arriving while ENDED with W empty is not resent by the refusal itself
    r = Run()
    r(started(0, "r1"), ended(10, "r1"))
    out = r(ev("turn_refused", 20, ref="m2", reason="busy"))
    assert out == [] and "m2" in r.s().refused
    r(ev("work_ended", 30, work="none"))
    assert [a["ref"] for a in r.of("resend")] == ["m2"]
    # with work pending, it waits for the work to end
    r = Run()
    r(started(0, "r1"), ev("work_started", 1, work="w", wkind="command", label="make"),
      ev("turn_refused", 2, ref="m1", reason="busy"), ended(3, "r1"))
    assert not r.of("resend")
    r(ev("work_ended", 50, work="w"))
    assert len(r.of("resend")) == 1
    # never while BACKOFF, RECOVERING, ESCALATED; never after session_closed
    for prelude in ([started(0, "r1"), failed(1, "r1")], [started(0, "r1"), failed(1, "r1"), tick(100)],
                    [started(0, "r1"), failed(1, "r1", "401 unauthorized")]):
        r = Run()
        r(prelude, ev("turn_refused", 101, ref="m1", reason="busy"), ev("work_ended", 102, work="none"))
        assert not r.of("resend"), r.s().state
    r = Run()
    r(started(0, "r1"), ev("turn_refused", 1, ref="m1", reason="busy"), ev("session_closed", 2, reason="archived"),
      ended(3, "r1"), ev("work_ended", 4, work="x"))
    assert not r.of("resend")


def test_C33_refused_ref_expires_with_one_notify():
    r = Run()
    r(started(0, "r1"), ev("turn_refused", 5, ref="m1", reason="busy"))
    r(ticks(6, 21604, 600))
    assert not r.of("notify", "refused_expired")
    r(tick(21605), ticks(21606, 30000, 600))
    exp = r.of("notify", "refused_expired")
    assert len(exp) == 1 and exp[0]["level"] == "info"
    assert "m1" not in r.s().refused


def test_C34_suspect_with_work_waits_then_rearms_after_work_ends():
    r = Run()
    r(started(0, "r1"), ev("work_started", 1, work="w", wkind="command", label="build"), ended(10, "r1", "none"))
    r(ticks(11, 2000, 30))
    assert not r.of("continue") and not r.of("notify", "stall") and r.s().state == "SUSPECT"
    r(ev("work_ended", 2000, work="w"))
    r(ticks(2001, 2599, 1))
    assert not r.of("continue")
    r(tick(2600))
    assert len(r.of("continue")) == 1 and r.s().state == "RECOVERING"


def test_C34a_wait_until_with_ref_resends_not_continues():
    r = Run()
    r(started(0, "r1"), ev("turn_refused", 5, ref="m1", reason="busy"))
    r(ev("work_started", 6, work="w", wkind="timer", label="cron", due=500), ended(10, "r1", "wait_until", due=1000))
    assert not r.of("resend")
    r(ev("work_ended", 11, work="w"))  # resend check: state WAITING, W empty -> resend here
    assert len(r.of("resend")) == 1
    r = Run()
    r(started(0, "r1"), ended(10, "r1", "wait_until", due=1000), ev("turn_refused", 20, ref="m1", reason="busy"))
    assert not r.of("resend")
    r(ticks(21, 999, 30))
    assert not r.of("resend")
    r(tick(1000))
    assert [a["type"] for a in r.acts] == ["resend"]
    assert not r.of("continue") and r.s().auto_log == []
    assert r.s().state == "RECOVERING" and r.s().recovery == [r.of("resend")[0]["id"]]
    out = r(ev("action_result", 1001, action=r.of("resend")[0]["id"], ok=False, note="exit 1"))
    assert [a["kind"] for a in out] == ["retry_undelivered"]


def test_C34b_escalated_emits_no_wake_until_the_agent_runs_again():
    r = Run()
    r(started(0, "r1"), ev("run_queued", 5, run="q1"), failed(10, "r1", "401 unauthorized"),
      ev("run_queued", 20, run="q2"), ev("turn_refused", 21, ref="m1", reason="busy"))
    r(ticks(22, 5000, 30), ev("work_ended", 5001, work="x"))
    r(failed(5002, "r1", "401 unauthorized"), failed(5003, "r1", "quota exceeded"), failed(5004, "r2", "oom"))
    r(ended(5005, "r1"))  # a late end for the escalating run changes nothing
    assert r.s().state == "ESCALATED"
    assert not r.of("retry") and not r.of("continue") and not r.of("resend")
    assert len(r.of("notify", "fail_closed")) == 1  # once per run (r1)
    r(failed(5006, "r2", "401 unauthorized"))
    assert len(r.of("notify", "fail_closed")) == 2
    r(ended(5010, "r3"))  # a turn end for another run: alive again, and the refused message is resent (C32)
    assert r.s().state == "RECOVERING" and len(r.of("resend")) == 1


def test_C35_unknown_liveness_never_continues():
    r = Run()
    r(started(0, "r1"), ended(10, "r1", "none"), ev("probe_failed", 20, probe="work"), ticks(21, 700, 10))
    assert not r.of("continue")
    st = r.of("notify", "stall_unverified")
    assert len(st) == 1 and st[0]["level"] == "info" and r.s().state == "ESCALATED"


def test_C36_second_stall_within_auto_reset_notifies():
    r = Run()
    r(started(0, "r1"), ended(10, "r1", "none"), ticks(11, 700, 10))
    assert len(r.of("continue")) == 1
    r(started(700, "r2"), ended(710, "r2", "none"), ticks(711, 1400, 10))
    assert len(r.of("continue")) == 1
    st = r.of("notify", "stall")
    assert len(st) == 1 and st[0]["level"] == "act" and r.s().state == "ESCALATED"


def test_C37_fourth_eligible_stall_in_an_hour_notifies():
    r = Run(P(auto_reset_s=0.0))
    t = 0
    for i in range(4):
        r(started(t, f"r{i}"), ended(t + 10, f"r{i}", "none"), ticks(t + 11, t + 700, 10))
        t += 720
    assert len(r.of("continue")) == 3
    assert len(r.of("notify", "stall")) == 1


def test_C38_require_marker_default_false():
    assert apply_markers("All done here.", 0.0) == ("done", None)
    assert apply_markers("All done here.", 0.0, require_marker=True) == ("none", None)
    m, due = apply_markers("report\n\nStop: waiting until 14:30\n", 1_700_000_000.0)
    assert m == "wait_until" and due > 1_700_000_000.0
    m, _ = apply_markers("report\nStop: waiting until 14:30", 0.0, require_marker=True)
    assert m == "wait_until"
    # default: an unmarked end is done and never enters SUSPECT
    r = Run()
    r(started(0, "r1"), ended(10, "r1", apply_markers("bye", 10.0)[0]), ticks(11, 3000, 60))
    assert r.s().state == "ENDED" and not r.acts


def test_C40_wait_until_continues_at_due_not_before():
    r = Run()
    r(started(0, "r1"), ended(10, "r1", "wait_until", due=5000), ticks(11, 4999, 60), tick(4999.9))
    assert not r.acts
    r(tick(5000))
    c = r.of("continue")
    assert len(c) == 1 and c[0]["reason"] == "wait_until" and c[0]["t"] == 5000
    # with awaited work at due: nothing; judged idle_s after W empties
    r = Run()
    r(started(0, "r1"), ev("work_started", 5, work="w", wkind="child", label="child"),
      ended(10, "r1", "wait_until", due=5000), ticks(11, 6000, 60))
    assert not r.acts
    r(ev("work_ended", 6000, work="w"), tick(6599))
    assert not r.acts
    r(tick(6600))
    assert r.of("continue")[0]["reason"] == "wait_until"


def test_C41_progress_keeps_a_long_turn_alive_silence_notifies_once():
    r = Run()
    r(started(0, "r1"))
    for t in range(600, 3 * 3600 + 1, 600):
        r(ev("progress", t, source="cpu"), tick(t + 1))
    assert not r.acts
    r = Run()
    r(started(0, "r1"), ticks(1, 1799, 60), tick(1799.9))
    assert not r.acts
    r(tick(1800), ticks(1801, 9000, 60))
    assert len(r.of("notify", "hung")) == 1 and not r.of("retry")


def test_C42_runaway_once_per_work_id():
    r = Run()
    r(started(0, "r1"), ev("work_started", 1, work="w1", wkind="command", label="docker compose up"),
      ev("work_started", 2, work="w2", wkind="subagent", label="sub"), ticks(3, 2700, 60))
    assert not r.of("notify", "runaway")
    r(ticks(2701, 20000, 60))
    rw = r.of("notify", "runaway")
    assert len(rw) == 1 and "docker compose up" in rw[0]["detail"]


def test_C43_orphans_by_state_level_and_recycled_pid():
    for state_prelude in ([started(0, "r1"), ended(10, "r1")],
                          [started(0, "r1"), ended(10, "r1", "wait")],
                          [started(0, "r1"), failed(10, "r1", "401 unauthorized")],
                          [started(0, "r1"), ev("session_closed", 10, reason="archived")]):
        for pstate, level in (("idle", "info"), ("busy", "act"), ("zombie", "act")):
            r = Run()
            r(state_prelude, ev("proc_seen", 20, pid=42, start="100", cmd="node server.js", pstate=pstate),
              ticks(21, 79, 1))
            assert not r.of("notify", "orphan")
            r(tick(80), ticks(81, 500, 30))
            o = r.of("notify", "orphan")
            assert len(o) == 1 and o[0]["level"] == level, (state_prelude[-1]["kind"], pstate)
            r(ev("proc_gone", 501, pid=42, start="100"),
              ev("proc_seen", 502, pid=42, start="900", cmd="node server.js", pstate=pstate), ticks(503, 700, 30))
            assert len(r.of("notify", "orphan")) == 2
    # not in RUNNING
    r = Run()
    r(started(0, "r1"), ev("proc_seen", 1, pid=42, start="100", cmd="x", pstate="busy"), ticks(2, 1000, 30))
    assert not r.of("notify", "orphan")


def test_C44_processes_are_not_liveness_and_stalls_name_them():
    r = Run()
    r(started(0, "r1"), ev("proc_seen", 5, pid=7, start="1", cmd="vite dev", pstate="busy"),
      ended(10, "r1", "none"), ticks(11, 700, 10))
    c = r.of("continue")
    assert len(c) == 1 and "vite dev" in c[0]["detail"] and "still running" in c[0]["detail"]


def test_C45_parent_gone_routes_every_notify_to_fallback():
    r = Run()
    r(started(0, "r1"), ev("parent_gone", 1, reason="archived"))
    pg = r.of("notify", "parent_gone")
    assert len(pg) == 1 and pg[0]["to"] == "fallback"
    r(failed(5, "r1", "401 unauthorized"), started(100, "r2"), ticks(101, 3000, 60))
    notes = r.of("notify")
    assert len(notes) >= 3 and all(a["to"] == "fallback" for a in notes)
    r2 = Run()
    r2(started(0, "r1"), failed(5, "r1", "401 unauthorized"))
    assert r2.of("notify")[0]["to"] == "parent"


def test_C43_grace_counts_from_the_last_turn_end():
    # seen mid-turn: grace starts at the turn end, not at first sight
    r = Run()
    r(started(0, "r1"), ev("proc_seen", 1, pid=42, start="100", cmd="x", pstate="busy"), ended(1000, "r1"),
      ticks(1001, 1059, 1))
    assert not r.of("notify", "orphan")
    r(tick(1060))
    assert len(r.of("notify", "orphan")) == 1
    # a later turn end moves the deadline
    r = Run()
    r(ended(10, "r1"), ev("proc_seen", 20, pid=42, start="100", cmd="x", pstate="idle"), ended(70, "r2"),
      ticks(71, 129, 1))
    assert not r.of("notify", "orphan")
    r(tick(130))
    assert len(r.of("notify", "orphan")) == 1


def test_C38_runtime_default_is_the_config_default():
    from deadturn.config import Config, parse
    assert Config().require_marker is False and parse({}).require_marker is False
    cfg = parse({})
    assert apply_markers("I will keep going.", 0.0, cfg.markers, cfg.require_marker) == ("done", None)


def test_C17_a_late_end_of_a_run_that_died_is_not_healthy():
    r = Run()
    r(started(0, "r1"), failed(10, "r1"), ticks(11, 60, 1))
    assert len(r.of("retry")) == 1
    attempts = list(r.s().breaker.attempts)
    r(ended(130, "r1"))
    assert r.s().breaker.attempts == attempts


def test_C32_a_ref_refused_again_after_its_resend_goes_to_a_human():
    r = Run()
    r(ev("turn_refused", 0, ref="m1"), ended(5, "r1"))
    assert len(r.of("resend")) == 1
    r(started(10, "r2"), ev("turn_refused", 11, ref="m1"), ended(20, "r2"), ticks(21, 30000, 600))
    assert len(r.of("resend")) == 1
    n = r.of("notify", "refused_expired")
    assert len(n) == 1 and "m1" in n[0]["detail"]


def test_C34_the_stall_delay_restarts_when_work_empties_before_it_fires():
    r = Run()
    r(started(0, "r1"), ended(10, "r1", "none"), ev("work_started", 100, work="w", wkind="command"),
      ev("work_ended", 200, work="w"), ticks(201, 799, 1))
    assert not r.of("continue") and not r.of("notify", "stall")
    r(tick(800))
    assert len(r.of("continue")) == 1


def test_C30_the_stuck_delay_restarts_when_work_empties_before_it_fires():
    r = Run()
    r(ev("run_queued", 0, run="q1"), ev("work_started", 100, work="w", wkind="command"),
      ev("work_ended", 200, work="w"), ticks(201, 499, 1))
    assert r.s().pending is None
    r(tick(500))
    assert r.s().pending is not None and r.s().pending.cls == "stuck"


def test_C30c_a_withdrawn_queued_run_never_ends_the_live_turn():
    r = Run()
    r(started(0, "r1"), ev("run_queued", 10, run="q2"), ended(20, "q2", "wait"))
    assert r.s().state == "RUNNING" and r.s().queued is None
    r(ev("run_failed", 30, vanished=True), ticks(31, 120, 5))
    assert [a["run"] for a in r.of("retry")] == ["r1"]
    # a message queued after a death supersedes its retry (section 5); withdrawing it leaves the session waiting
    # on its human, with no retry and no stuck death
    r = Run()
    r(started(0, "r1"), failed(5, "r1"), ev("run_queued", 6, run="q2"), ended(7, "q2", "wait"), ticks(8, 1000, 5))
    assert r.s().state == "WAITING" and r.s().queued is None and (r.s().run, r.s().last_end) == ("r1", 5.0) and not r.of("retry")


def test_C32_a_resend_is_a_recovery_and_its_failed_delivery_goes_to_a_human():
    r = Run()
    r(started(0, "r1"), ev("turn_refused", 1, ref="m1"), ended(10, "r1"))
    rs = r.of("resend")
    assert len(rs) == 1 and r.s().state == "RECOVERING"
    r(ev("action_result", 11, action=rs[0]["id"], ok=False))
    assert r.s().state == "ESCALATED" and len(r.of("notify", "retry_undelivered")) == 1


def test_C32_a_resend_on_entering_suspect_is_a_recovery_too():
    # a turn that ends with no marker, or a roll, runs the resend check on entering SUSPECT
    for last in (lambda: ended(10, "r1", "none"), lambda: ev("roll", 10, run="r1")):
        r = Run()
        r(started(0, "r1"), ev("turn_refused", 1, ref="m1"), last())
        rs = r.of("resend")
        assert len(rs) == 1 and r.s().state == "RECOVERING" and r.s().recovery == [rs[0]["id"]]
        r(ev("action_result", 11, action=rs[0]["id"], ok=False))
        assert r.s().state == "ESCALATED" and len(r.of("notify", "retry_undelivered")) == 1
        r(tick(5000))
        assert r.of("continue") == []  # the stall timer left behind never fires a continue


def test_C30c_a_withdrawal_beyond_the_queue_slot_never_ends_the_live_turn():
    # two messages queued behind a live turn; the first is withdrawn (or refused) while the second holds the slot
    for gone in (lambda: [ended(30, "q2", "wait")],
                 lambda: [ev("turn_refused", 30, ref="q2"), ended(30, "q2", "wait")]):
        r = Run()
        r(started(0, "r1"), ev("run_queued", 10, run="q2"), ev("run_queued", 20, run="q3"), *gone(),
          *ticks(31, 900, 15.0))
        assert r.s().state == "RUNNING" and r.acts == []


def test_C34_timer_work_leaves_W_at_its_due():
    # a scheduled wake due at 50 s that never came: past its due it no longer holds the session alive
    p = P()
    evs = [started(0, "r1"), ev("work_started", 10, work="w1", wkind="timer", due=50.0), ended(20, "r1", "none")]
    st, acts = fold(evs + ticks(21, 50 + p.idle_s + 30), p)
    assert "w1" not in st.sessions["s"].work
    assert [a["type"] for a in acts] == ["continue"]
    assert acts[0]["t"] == 50 + p.idle_s
    # one due in the future holds it alive until then
    st, acts = fold([started(0, "r1"), ev("work_started", 10, work="w1", wkind="timer", due=5000.0),
                     ended(20, "r1", "none")] + ticks(21, 4000), p)
    assert acts == [] and "w1" in st.sessions["s"].work
