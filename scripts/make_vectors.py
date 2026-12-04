#!/usr/bin/env python3
"""Write the golden vectors in tests/vectors/ from FORENSICS counts. Synthetic ids only; no real session, text or path.

usage: python3 scripts/make_vectors.py            # rewrite the vectors and their expected actions
       python3 scripts/make_vectors.py --big N    # print an N-event replay vector to stdout (bench input)
"""

import argparse
import os
import random
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from deadturn.core import dumps, fold  # noqa: E402

T0 = 1_764_800_000.0  # a fixed epoch: vectors never read the clock
VEC = os.path.join(ROOT, "tests", "vectors")


class W:
    def __init__(self):
        self.evs, self.n = [], 0

    def __call__(self, t, kind, session=None, **f):
        e = {"v": 1, "eid": f"v{self.n:06d}", "t": T0 + t, "kind": kind}
        self.n += 1
        if session is not None:
            e["session"] = session
        e.update(f)
        self.evs.append(e)

    def ticks(self, a, b, every=15.0):
        t = a
        while t <= b:
            self(t, "tick")
            t += every

    def sorted(self):
        return sorted(self.evs, key=lambda e: (e["t"], e["eid"]))


def wave():
    """FORENSICS 1.2: one hour, six sessions die (5 oom, 1 provider) when a memory slice hits its cap.
    Before the wave, two of them died once and were retried; one (w5) then ran healthy, one (w6) did not."""
    w = W()
    w(0, "turn_started", "w5", run="a1")
    w(60, "run_failed", "w5", run="a1", error="process killed: out of memory")
    w(100, "turn_started", "w5", run="a2")
    w(800, "turn_ended", "w5", run="a2", marker="done")
    w(200, "turn_started", "w6", run="b1")
    w(300, "run_failed", "w6", run="b1", error="API Error: 529 overloaded")
    w(420, "turn_started", "w6", run="b2")
    for i, s in enumerate(("w1", "w2", "w3", "w4")):
        w(900 + i * 20, "turn_started", s, run="c1")
    w(1250, "turn_started", "w5", run="a3")
    w(1500, "run_failed", "w1", run="c1", error="out of memory")
    w(1510, "run_failed", "w6", run="b2", error="API Error: 529 overloaded")
    for i, s in enumerate(("w2", "w3", "w4", "w5")):
        w(1530 + i * 10, "run_failed", s, run="a3" if s == "w5" else "c1", error="out of memory")
    w.ticks(0, 2400)
    return w.sorted()


def roll():
    """FORENSICS 1.3: 105 sessions not running 300 s after a context roll. 98 hold awaited work (86 background
    commands, 10 child sessions, 2 subagents); 7 are idle."""
    w = W()
    mix = ["command"] * 86 + ["child"] * 10 + ["subagent"] * 2 + [None] * 7
    for i, wkind in enumerate(mix):
        s, t = f"r{i:03d}", i * 2.0
        w(t, "turn_started", s, run="x1")
        if wkind:
            w(t + 1, "work_started", s, work=f"w{i}", wkind=wkind, label=f"{wkind} {i}")
        w(t + 60, "roll", s, run="x1")
    w.ticks(0, 105 * 2 + 60 + 300 + 120)
    return w.sorted()


def big(n, seed=1):
    """A mixed replay vector of about n events over 50 sessions (bench input)."""
    rng = random.Random(seed)
    w = W()
    t = 0.0
    runs = {}
    while len(w.evs) < n:
        t += rng.choice([0.5, 1, 2, 5])
        s = f"b{rng.randrange(50):02d}"
        k = rng.random()
        r = runs.get(s, 0)
        if k < 0.25:
            runs[s] = r + 1
            w(t, "turn_started", s, run=f"u{r + 1}")
        elif k < 0.45:
            w(t, "turn_ended", s, run=f"u{r}", marker=rng.choice(["done", "wait", "none"]))
        elif k < 0.5:
            w(t, "run_failed", s, run=f"u{r}", error=rng.choice(["out of memory", "429", "quota", "boom"]))
        elif k < 0.6:
            w(t, "work_started", s, work=f"w{rng.randrange(5)}", wkind=rng.choice(["command", "child"]))
        elif k < 0.7:
            w(t, "work_ended", s, work=f"w{rng.randrange(5)}")
        elif k < 0.85:
            w(t, "progress", s, source="tool")
        else:
            w(t, "tick")
    return w.sorted()


def write(name, evs):
    with open(os.path.join(VEC, name + ".jsonl"), "w", encoding="utf-8") as f:
        f.write("".join(dumps(e) + "\n" for e in evs))
    _, acts = fold(evs)
    with open(os.path.join(VEC, name + ".expected.jsonl"), "w", encoding="utf-8") as f:
        f.write("".join(dumps(a) + "\n" for a in acts))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--big", type=int)
    a = ap.parse_args()
    if a.big:
        sys.stdout.write("".join(dumps(e) + "\n" for e in big(a.big)))
        return
    os.makedirs(VEC, exist_ok=True)
    write("wave", wave())
    write("roll", roll())
    write("mixed", big(3000, seed=2))


if __name__ == "__main__":
    main()
