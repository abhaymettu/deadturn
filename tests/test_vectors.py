"""Golden vectors: C2 (byte-identical replay), C29 (OOM wave), C39 (post-roll liveness)."""

import os
import subprocess
import sys

from deadturn import log
from deadturn.config import load
from deadturn.core import Policy, dumps, fold

VEC = os.path.join(os.path.dirname(__file__), "vectors")
NAMES = ("wave", "roll", "mixed")


def _replay(name, *extra):
    return subprocess.run([sys.executable, "-m", "deadturn", "--config", os.devnull, "replay",
                           os.path.join(VEC, name + ".jsonl"), *extra], capture_output=True, check=True).stdout


def test_C2_replay_is_byte_identical_across_runs_processes_and_machines():
    for name in NAMES:
        expected = open(os.path.join(VEC, name + ".expected.jsonl"), "rb").read()  # written on another machine
        a, b = _replay(name), _replay(name)
        assert a == b == expected, name
        evs, _ = log.read_all(os.path.join(VEC, name + ".jsonl"))
        _, acts = fold(evs)
        assert "".join(dumps(x) + "\n" for x in acts).encode() == expected
        assert expected, name


def _left_without_retry(evs, acts):
    last_death = {}
    for e in evs:
        if e["kind"] == "run_failed":
            last_death[e["session"]] = e["run"]
    retried = {(a["session"], a["run"]) for a in acts if a["type"] == "retry"}
    return sorted(s for s, run in last_death.items() if (s, run) not in retried)


def test_C29_wave_old_policy_leaves_five_default_leaves_none():
    evs, _ = log.read_all(os.path.join(VEC, "wave.jsonl"))
    sessions = {e["session"] for e in evs if "session" in e}
    assert len(sessions) == 6
    old = load(os.path.join(VEC, "old-policy.toml")).policy
    _, acts_old = fold(evs, old)
    _, acts_new = fold(evs, Policy())
    assert len(_left_without_retry(evs, acts_old)) == 5
    assert _left_without_retry(evs, acts_new) == []
    kinds_old = sorted(a["kind"] for a in acts_old if a["type"] == "notify" and a["kind"] != "no_restart")
    assert kinds_old == ["breaker_open", "storm", "storm", "storm", "storm"]


STALL = ("continue", "stall", "stall_unverified")


def test_C39_roll_vector_seven_stalls_not_one_hundred_five():
    evs, _ = log.read_all(os.path.join(VEC, "roll.jsonl"))
    st, acts = fold(evs)
    stalls = [a for a in acts if a["kind"] in STALL]
    assert len({e["session"] for e in evs if "session" in e}) == 105
    assert len(stalls) == 7 and len({a["session"] for a in stalls}) == 7
    assert all(a["reason"] == "roll" for a in stalls)
    # the naive rule: not running roll_s after the roll means stalled
    rolled = {e["session"]: e["t"] for e in evs if e["kind"] == "roll"}
    naive = 0
    for sid, t in rolled.items():
        st_at, _ = fold([e for e in evs if e["t"] <= t + Policy().roll_s])
        naive += st_at.sessions[sid].state != "RUNNING"
    assert naive == 105


def test_C50c_replay_diff_prints_only_differences():
    same = _replay("wave", "--diff", os.path.join(VEC, "default-policy.toml"))
    assert same == b""
    out = _replay("wave", "--diff", os.path.join(VEC, "old-policy.toml")).decode().splitlines()
    minus = {l[2:] for l in out if l.startswith("- ")}
    plus = {l[2:] for l in out if l.startswith("+ ")}
    evs, _ = log.read_all(os.path.join(VEC, "wave.jsonl"))
    a = {dumps(x) for x in fold(evs)[1]}
    b = {dumps(x) for x in fold(evs, load(os.path.join(VEC, "old-policy.toml")).policy)[1]}
    assert minus == a - b and plus == b - a and minus and plus
