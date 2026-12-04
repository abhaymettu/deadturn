"""Deaths, breaker, storm guard and backoff: C15 to C28."""

from helpers import P, Run, ended, ev, failed, started, tick, ticks

from deadturn.core import unit


def die_retry(r, run, t0, err="out of memory", s="s"):
    """turn_started at t0, death at t0+10, ticks until the retry goes out (or not)."""
    r(started(t0, run, s), failed(t0 + 10, run, err, s), ticks(t0 + 11, t0 + 500, 5))


def test_C15_fail_closed_death_notifies_once_no_retry_no_attempt():
    r = Run()
    die_retry(r, "r1", 0)
    assert r.s().breaker.attempts == [r.of("retry")[0]["t"]]
    before = list(r.s().breaker.attempts)
    r(started(600, "r2"), failed(610, "r2", "Invalid API key: 401 unauthorized"), ticks(611, 5000, 60))
    assert len(r.of("notify", "fail_closed")) == 1
    assert r.of("notify", "fail_closed")[0]["level"] == "act"
    assert "auth" in r.of("notify", "fail_closed")[0]["detail"]
    assert len(r.of("retry")) == 1
    assert r.s().breaker.attempts == before
    assert r.s().state == "ESCALATED"


def test_C16_two_deaths_retry_third_opens_breaker():
    r = Run()
    die_retry(r, "r1", 0)
    die_retry(r, "r2", 600)
    assert len(r.of("retry")) == 2
    r(started(1200, "r3"), failed(1210, "r3"), ticks(1211, 1700, 5))
    assert len(r.of("retry")) == 2
    assert len(r.of("notify", "breaker_open")) == 1
    assert r.s().breaker.state == "OPEN" and r.s().state == "ESCALATED"


def test_C17_healthy_turn_clears_attempts_one_second_short_does_not():
    for length, opens in ((120, False), (119, True)):
        r = Run()
        die_retry(r, "r1", 0)
        die_retry(r, "r2", 600)
        r(started(1200, "r3"), ended(1200 + length, "r3"))
        r(started(1400, "r4"), failed(1410, "r4"), ticks(1411, 1900, 5))
        assert bool(r.of("notify", "breaker_open")) is opens, length
        assert len(r.of("retry")) == (2 if opens else 3)


def test_C18_attempts_older_than_window_do_not_count():
    r = Run()
    die_retry(r, "r1", 0)
    die_retry(r, "r2", 600)
    first = r.of("retry")[0]["t"]
    t = first + 1800 + 1  # the first attempt has aged out; the second has not
    r(started(t, "r3"), failed(t + 10, "r3"), ticks(t + 11, t + 500, 5))
    assert not r.of("notify", "breaker_open")
    assert len(r.of("retry")) == 3


def _open(r):
    die_retry(r, "r1", 0)
    die_retry(r, "r2", 600)
    r(started(1200, "r3"), failed(1210, "r3"))
    assert r.s().breaker.state == "OPEN"
    return r.s().breaker.opened_at


def test_C19_one_probe_after_cooldown_half_open_at_emission_second_death_reopens():
    r = Run()
    opened = _open(r)
    # inside the cooldown: a death notifies, no retry
    r(started(opened + 100, "r4"), failed(opened + 110, "r4"), ticks(opened + 111, opened + 400, 5))
    assert len(r.of("retry")) == 2 and len(r.of("notify", "breaker_open")) == 2
    t = opened + 1800 + 10
    r(started(t, "r5"), failed(t + 10, "r5"))
    assert r.s().state == "BACKOFF"
    assert r.s().breaker.state == "OPEN"  # not HALF_OPEN until the probe is emitted
    r(ticks(t + 11, t + 400, 5))
    assert len(r.of("retry")) == 3
    assert r.s().breaker.state == "HALF_OPEN"
    r(started(t + 500, "r6"), failed(t + 510, "r6"), ticks(t + 511, t + 900, 5))
    assert len(r.of("retry")) == 3
    assert r.s().breaker.state == "OPEN" and r.s().state == "ESCALATED"
    assert len(r.of("notify", "breaker_open")) == 3


def test_C19a_retry_dropped_before_emission_spends_nothing():
    # dropped by a turn_started in BACKOFF, breaker CLOSED
    r = Run()
    die_retry(r, "r1", 0)
    before = (r.s().breaker.state, list(r.s().breaker.attempts))
    r(started(600, "r2"), failed(610, "r2"), started(612, "r3"), ticks(613, 900, 5))
    assert (r.s().breaker.state, r.s().breaker.attempts) == before
    # dropped by a turn_started in BACKOFF while OPEN past cooldown: stays OPEN
    r = Run()
    opened = _open(r)
    t = opened + 1900
    r(started(t, "r4"), failed(t + 10, "r4"), started(t + 12, "r5"), ticks(t + 13, t + 400, 5))
    assert r.s().breaker.state == "OPEN" and r.s().breaker.opened_at == opened
    # dropped by a full storm guard
    r = Run(P(storm_per_hour=1))
    die_retry(r, "a1", 0, s="other")
    r(started(600, "r1"), failed(610, "r1"))
    before = (r.s().breaker.state, list(r.s().breaker.attempts))
    r(ticks(611, 900, 5))
    assert r.of("notify", "storm", "s")
    assert (r.s().breaker.state, r.s().breaker.attempts) == before


def test_C20_healthy_run_in_half_open_closes_with_no_attempts():
    r = Run()
    opened = _open(r)
    t = opened + 1900
    r(started(t, "r4"), failed(t + 10, "r4"), ticks(t + 11, t + 400, 5))
    assert r.s().breaker.state == "HALF_OPEN"
    r(started(t + 500, "r5"), ended(t + 700, "r5"))
    assert r.s().breaker.state == "CLOSED" and r.s().breaker.attempts == []


def test_C21_storm_guard_full_escalates_without_retry_or_later_no_restart():
    r = Run()
    for i in range(20):
        r(started(i, "r1", f"s{i:02d}"), failed(i + 1, "r1", s=f"s{i:02d}"))
    r(ticks(30, 200, 5))
    assert len(r.of("retry")) == 20
    r(started(400, "z1", "z"), failed(410, "z1", s="z"))
    breaker = (r.s("z").breaker.state, list(r.s("z").breaker.attempts))
    r(ticks(411, 3000, 30))
    assert not r.of("retry", session="z")
    assert len(r.of("notify", "storm", "z")) == 1
    assert r.s("z").state == "ESCALATED"
    assert (r.s("z").breaker.state, r.s("z").breaker.attempts) == breaker
    assert not r.of("notify", "no_restart", "z")


def test_C22_storm_guard_counts_retries_not_deaths():
    r = Run()
    for i in range(50):
        r(started(i * 10, "r1", f"f{i}"), failed(i * 10 + 5, "r1", "quota exceeded", f"f{i}"))
    assert len(r.of("notify", "fail_closed")) == 50
    r(started(600, "r1"), failed(610, "r1"), ticks(611, 900, 5))
    assert len(r.of("retry", session="s")) == 1


def test_C23_backoff_steps_and_seeded_jitter():
    def due_of(seed, n_prior, err="out of memory", max_retries=3):
        r = Run(P(seed=seed, max_retries=max_retries))
        for i in range(n_prior):
            die_retry(r, f"p{i}", i * 600)
        t = n_prior * 600
        r(started(t, "rx"), failed(t + 10, "rx", err))
        return r.s().pending.due - (t + 10)

    u = unit("0", "s", "rx", 1)
    assert abs(due_of("0", 0) - 15 * (1 + 0.5 * u)) < 1e-9
    assert abs(due_of("0", 1) - 60 * (1 + 0.5 * unit("0", "s", "rx", 2))) < 1e-9
    assert abs(due_of("0", 2) - 60 * (1 + 0.5 * unit("0", "s", "rx", 3))) < 1e-9  # last step past the list
    assert abs(due_of("0", 0, "429 rate limit") - 60 * (1 + 0.5 * u)) < 1e-9  # slow class
    assert due_of("0", 0) == due_of("0", 0)
    assert due_of("0", 0) != due_of("1", 0)
    for seed in ("0", "1", "abc"):
        d = due_of(seed, 0)
        assert 15 <= d <= 22.5


def test_C24_turn_started_in_backoff_drops_retry_silently():
    r = Run()
    r(started(0, "r1"), failed(10, "r1"))
    assert r.s().state == "BACKOFF"
    out = r(started(12, "r2"))
    assert out == [] and r.s().state == "RUNNING" and r.s().pending is None
    r(ticks(13, 500, 5))
    assert not r.of("retry")


def test_C25_newer_death_in_backoff_replaces_run_keeps_due():
    r = Run()
    r(started(0, "r1"), failed(10, "r1"))
    due = r.s().pending.due
    for i in range(100):
        r(failed(10 + (due - 10) * i / 200, f"n{i}"))
    assert r.s().pending.due == due and r.s().pending.run == "n99"
    r(tick(due - 0.001))
    assert not r.of("retry")
    r(tick(due), ticks(due + 1, due + 600, 5))
    retries = r.of("retry")
    assert len(retries) == 1 and retries[0]["run"] == "n99" and retries[0]["t"] == due
    # a newer fail-closed death drops the retry and escalates
    r = Run()
    r(started(0, "r1"), failed(10, "r1"), failed(11, "r2", "401 unauthorized"), ticks(12, 500, 5))
    assert not r.of("retry") and r.s().state == "ESCALATED" and r.of("notify", "fail_closed")


def test_C26_attempt_spent_at_emission_without_any_result():
    r = Run()
    die_retry(r, "r1", 0)
    assert len(r.s().breaker.attempts) == 1  # no action_result arrived
    die_retry(r, "r2", 600)
    r(started(1200, "r3"), failed(1210, "r3"))
    assert r.of("notify", "breaker_open")


def test_C27_undelivered_recovery_escalates_late_failure_of_old_id_does_not():
    r = Run()
    die_retry(r, "r1", 0)
    first = r.of("retry")[0]["id"]
    r(started(600, "r2"), failed(610, "r2"), ticks(611, 900, 5))
    second = r.of("retry")[1]["id"]
    assert r.s().state == "RECOVERING"
    out = r(ev("action_result", 901, action=first, ok=False, note="late"))
    assert out == [] and r.s().state == "RECOVERING"
    out = r(ev("action_result", 902, action=second, ok=False, note="exit 1"))
    assert [a["kind"] for a in out] == ["retry_undelivered"]
    assert r.s().state == "ESCALATED"


def test_C28_no_restart_after_recover_s():
    r = Run()
    die_retry(r, "r1", 0)
    t = r.of("retry")[0]["t"]
    r(ticks(t + 1, t + 599, 1))
    assert not r.of("notify", "no_restart")
    r(tick(t + 600))
    assert len(r.of("notify", "no_restart")) == 1 and r.s().state == "ESCALATED"
    # a run_queued inside the window satisfies the deadline
    r = Run()
    die_retry(r, "r1", 0)
    t = r.of("retry")[0]["t"]
    r(ev("run_queued", t + 30, run="r2"), started(t + 40, "r2"), ticks(t + 41, t + 900, 10))
    assert not r.of("notify", "no_restart")
